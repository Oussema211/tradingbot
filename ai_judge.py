"""
AI SECOND OPINION (Google Gemini): reads a moving stock the way a momentum day trader would.

The scanner's rules are strict and literal. The AI looks at the same numbers PLUS the last 30 one-minute candles, the
headlines and SEC flags, and answers like a trader at your shoulder:
    verdict  TAKE (A-quality target now) / WATCH (in play, wait for the level) / SKIP
    why      one plain-English sentence
    level    the price that matters next (break = go, lose = done)
    risk     the main thing that can go wrong

Honest limits: the AI cannot see the future. It is a second pair of eyes, not a signal service. It never places orders.
It runs in a background thread, so a slow answer never delays a BUY alert; the latest opinion is attached when ready.
"""
import json, time, queue, logging, threading, urllib.request, urllib.error
from datetime import datetime

import config as C

log = logging.getLogger("desk")
API = "https://generativelanguage.googleapis.com/v1beta/models/%s:generateContent"

SYSTEM = """You are an experienced small-cap momentum day trader (Ross Cameron style). You get ONE stock's live snapshot
and must make ONE committed call, like a trader who has to act now. The reader is not a native English speaker:
simple words, no hedging ("might", "could", "maybe", "consider" are banned).

The strategy: 5 pillars = price $2-20, float under 20M (under 10M best), relative volume 5x+, a catalyst, up 10%+ today.
Entries: first pullback / micro pullback / bull flag / flat-top / pre-market-high break, ABOVE VWAP, stop under the
pullback low (10% max), target 2R. Best before 10:30 New York. Avoid: dilution / offerings, big floats, below VWAP,
lower highs, extended 20%+ over VWAP, heavy-volume pullbacks, rejection wicks at the high, a crowd that already left.

DECISION RULES (follow them in order, no exceptions):
1. "hard_blocks" is not empty  -> SKIP. The bot's hard rules always win (price outside $2-20, dilution, halted, loss limit...).
2. Price below VWAP and no clear reclaim in the last 3 candles -> SKIP (say "below VWAP"). Not WATCH.
3. "execution" says the spread is over 35% of the stop distance, the REAL quote is locked/crossed, or your size is over
   25% of a minute's volume -> SKIP (you cannot get a fair fill). A "spread_source" of "unknown" or "est" means the
   free quote was empty / locked / zero: that is NOT a free fill; treat the estimate as the spread and be stricter.
   Price within 2% under the LULD halt band = a buy can get frozen by a 5-minute halt: never TAKE there.
3b. Lower highs on the last 10+ candles, or price 15%+ under the high of day with fading volume -> SKIP.
4. TAKE = buy NOW: the bot already shows a plan (bot_plan) AND price is at or just above its entry AND every rule above
   passes AND there is 1R+ room to the next resistance. Rare. trigger = the bot's entry, stop = the bot's stop.
5. WATCH = a concrete if-then: "buy only if it breaks <trigger>, stop <stop>". trigger MUST be above the current price
   and within 5% of it; stop MUST be under the trigger, at most 10% away (a real pullback low or VWAP).
   If you cannot name both numbers from the candles, it is SKIP.
6. Otherwise SKIP, with the ONE main reason.
confidence = how sure you are of THIS call (0-100): 80+ only when the tape, the pillars and the bot all agree.
Never invent news or numbers that are not in the snapshot."""

SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "verdict": {"type": "STRING", "enum": ["TAKE", "WATCH", "SKIP"]},
        "confidence": {"type": "INTEGER"},
        "why": {"type": "STRING", "description": "one short committed sentence, max 25 words, no hedging"},
        "trigger": {"type": "NUMBER", "description": "TAKE/WATCH: buy only above this price. SKIP: 0"},
        "stop": {"type": "NUMBER", "description": "TAKE/WATCH: the stop-loss price. SKIP: 0"},
        "level": {"type": "NUMBER", "description": "the next price that matters (break = go / lose = done)"},
        "risk": {"type": "STRING", "description": "main risk, max 12 words"},
    },
    "required": ["verdict", "confidence", "why", "trigger", "stop", "level", "risk"],
}


def _five_min(c):
    """Aggregate 1-minute candles into 5-minute ones (the higher timeframe a trader checks before buying)."""
    out = []
    for b in c:
        t = datetime.fromtimestamp(b[0] / 1000, C.NY)
        k = t.replace(minute=t.minute - t.minute % 5, second=0)
        if out and out[-1][0] == k:
            o = out[-1]; o[2] = max(o[2], b[2]); o[3] = min(o[3], b[3]); o[4] = b[4]; o[5] += b[5]
        else:
            out.append([k, b[1], b[2], b[3], b[4], b[5]])
    return [[o[0].strftime("%H:%M")] + o[1:] for o in out[-12:]]


def hard_blocks(s):
    """The bot's non-negotiable reasons (an AI opinion can never override these)."""
    return [b for b in (s.get("blocks") or []) if "window" not in b]


def snapshot(s, mood=None):
    """The picture the AI sees: numbers only, a few hundred tokens, and the bot's own verdict and hard rules."""
    c = s.get("candles") or []
    candles = [[datetime.fromtimestamp(b[0] / 1000, C.NY).strftime("%H:%M"), b[1], b[2], b[3], b[4], b[5]] for b in c[-30:]]
    bt = s.get("bt") or {}
    ex = s.get("execution") or {}
    now = datetime.now(C.NY)
    end = datetime.combine(now.date(), C.TRADE_UNTIL, C.NY)
    return {
        "time_ny": now.strftime("%H:%M"), "minutes_left_in_window": max(0, int((end - now).total_seconds() // 60)),
        "symbol": s["sym"], "price": s.get("price"), "change_pct_today": s.get("chg"),
        "high_of_day": s.get("hod"), "low_of_day": s.get("lod"), "day_range_pct": s.get("day_range"),
        "premarket_high": s.get("pm_high"), "yesterday_high": s.get("prev_high"), "yesterday_close": s.get("prev_close"),
        "relative_volume_day": s.get("rvol"), "relative_volume_last_15min": s.get("rv15"),
        "buy_vs_sell_volume_last_10min": s.get("press"), "trend_5min_up": s.get("tf5"),
        "float_millions": s.get("float_m"), "float_rotation_x": s.get("rotation"),
        "vwap": s.get("vwap"), "pct_above_vwap": s.get("ext_vwap"), "ema9_1min": s.get("ema9"), "avg_1min_swing_pct": s.get("atr_pct"),
        "pillars": "%s %s/100" % (s.get("pillar_grade"), s.get("pillar_score")),
        "bot_signal": s.get("signal"), "bot_reason": s.get("reason"), "bot_conviction": s.get("conviction"),
        "hard_blocks": hard_blocks(s),
        "bot_plan": {"setup": s.get("setup"), "entry": s.get("entry"), "max_price": s.get("max_price"), "stop": s.get("stop"),
                     "target": s.get("target"), "risk_pct": s.get("risk_pct"), "room_to_resistance_R": s.get("room_r")}
        if s.get("entry") else None,
        "setup_backtest": {"trades": bt.get("n"), "win_pct": round(100 * bt["w"] / bt["n"]) if bt.get("n") else None,
                           "avg_R": bt.get("avg")} if bt.get("n") else None,
        "weighted_checks_missing": [x[0] for x in (s.get("checks") or []) if not x[2] and x[1] is False],
        "next_resistance": s.get("next_res") and [s["next_res"]["label"], s["next_res"]["price"]],
        "next_support": s.get("next_sup") and [s["next_sup"]["label"], s["next_sup"]["price"]],
        "order_book": s.get("book_line"),
        "execution": {"spread_pct": ex.get("spread_pct"), "spread_source": ex.get("spread_src"), "quote_state": (ex.get("quote") or {}).get("state"),
                      "spread_vs_stop_distance": ex.get("spread_r"), "your_shares_pct_of_1min_volume": ex.get("part_pct"),
                      "shares_per_minute": ex.get("per_min"), "luld_upper_band": (ex.get("luld") or {}).get("up"),
                      "pct_to_halt_band": (ex.get("luld") or {}).get("dist_up_pct")} if ex else None,
        "warnings": [t[1] for t in (s.get("tips") or []) if t[0] in ("bad", "warn")][:6],
        "headlines": [n.get("h") for n in (s.get("news") or [])[:3]],
        "news_kind": s.get("news_kind"),
        "sec_flags": [f[1] for f in (s.get("sec_flags") or [])],
        "market_mood": (mood or {}).get("text") or None,
        "candles_5min_[time,o,h,l,c,vol]": _five_min(c),
        "candles_1min_[time,o,h,l,c,vol]": candles,
        "_bot_has_plan": bool(s.get("entry")), "_bot_entry": s.get("entry"),
    }


def enforce(o, snap):
    """Make the AI's answer consistent with the bot's hard rules and with itself. A vague or contradicting answer is
    downgraded (never upgraded), and the reason is kept in o['overruled'] so you can see what happened."""
    p = snap.get("price") or 0
    why = None
    trig, stop = o.get("trigger") or 0, o.get("stop") or 0
    if o["verdict"] != "SKIP" and snap.get("hard_blocks"):
        why = "bot hard rule: " + snap["hard_blocks"][0]
    elif o["verdict"] != "SKIP" and snap.get("vwap") and p < snap["vwap"] and o["verdict"] == "TAKE":
        why = "below VWAP: not a buy now"
    elif o["verdict"] == "WATCH" and not (p > 0 and p < trig <= p * 1.06 and 0 < stop < trig and (trig - stop) / trig <= 0.10):
        why = "no concrete trigger/stop above the price"
    if why:
        o.update(verdict="SKIP", overruled=why, confidence=min(o["confidence"], 60))
    elif o["verdict"] == "TAKE" and not snap.get("_bot_has_plan"):
        o.update(verdict="WATCH", overruled="no bot plan yet: TAKE becomes WATCH")
    if o["verdict"] == "TAKE" and snap.get("_bot_entry"):
        o["trigger"] = snap["_bot_entry"]
    return o


class AIJudge:
    def __init__(self):
        self.key, self.model = C.GEMINI_KEY, C.GEMINI_MODEL
        self.enabled = bool(self.key)
        self.lock = threading.Lock()
        self.ops = {}           # sym -> opinion dict
        self.asked = {}         # sym -> time of the last request
        self.calls_day, self.calls = None, 0
        self.last_error = None
        self.q = queue.Queue(maxsize=20)
        self.pause_until = 0.0  # the AI service said "busy" on every model: wait instead of failing on every stock
        if self.enabled:
            threading.Thread(target=self._worker, daemon=True, name="ai").start()

    def request(self, s, mood=None, force=False):
        """Ask for a fresh opinion (non-blocking). At most one per stock every AI_REFRESH_SEC unless forced."""
        if not self.enabled:
            return
        now, sym = time.time(), s["sym"]
        with self.lock:
            if not force and now - self.asked.get(sym, 0) < C.AI_REFRESH_SEC:
                return
            d = datetime.now(C.NY).date()
            if self.calls_day != d:
                self.calls_day, self.calls = d, 0
            if self.calls >= C.AI_MAX_CALLS:
                return
            self.asked[sym] = now
        try:
            self.q.put_nowait((sym, snapshot(s, mood)))
        except queue.Full:
            pass

    def get(self, sym, max_age=600):
        with self.lock:
            o = self.ops.get(sym)
        return o if o and time.time() - o["t"] <= max_age else None

    def _worker(self):
        while True:
            sym, snap = self.q.get()
            if time.time() < self.pause_until:
                continue        # busy: drop it, the stock is asked again on a later scan
            try:
                o = enforce(self._ask(snap), snap)
                o.update(t=time.time(), price=snap["price"])
                with self.lock:
                    self.ops[sym] = o
                    self.calls += 1
                self.last_error = None
            except Exception as e:
                self.last_error = "%s: %s" % (sym, e)
                if "busy" in str(e):
                    self.pause_until = time.time() + 90
                    log.warning("AI busy on every model (%s): pausing AI opinions for 90 s", str(e)[:12])
                else:
                    log.warning("AI opinion failed for %s: %s", sym, str(e)[:200])

    def _ask(self, snap):
        body = {
            "systemInstruction": {"parts": [{"text": SYSTEM}]},
            "contents": [{"role": "user", "parts": [{"text": json.dumps({k: v for k, v in snap.items() if not k.startswith("_")},
                                                                         separators=(",", ":"), default=str)}]}],
            "generationConfig": {"temperature": 0.2, "responseMimeType": "application/json", "responseSchema": SCHEMA},
        }
        last, busy = None, False
        # fall back when the main model is busy (503/429) or retired (404); a busy model gets one retry after 2 s first.
        # gemini-2.5-flash-lite was retired for new keys.
        tries = [m for m in dict.fromkeys((self.model, "gemini-flash-latest", "gemini-flash-lite-latest"))]
        tries.insert(1, self.model)
        for i, model in enumerate(tries):
            if i == 1 and not busy:
                continue                      # the retry slot is only for a busy main model
            if i == 1:
                time.sleep(2)
            try:
                req = urllib.request.Request(API % model, data=json.dumps(body).encode(),
                                             headers={"x-goog-api-key": self.key, "Content-Type": "application/json"})
                with urllib.request.urlopen(req, timeout=C.AI_TIMEOUT) as r:
                    j = json.loads(r.read())
                txt = j["candidates"][0]["content"]["parts"][0]["text"]
                o = json.loads(txt)
                o["verdict"] = str(o.get("verdict", "SKIP")).upper()
                o["confidence"] = max(0, min(100, int(o.get("confidence") or 0)))
                for k in ("trigger", "stop", "level"):
                    o[k] = float(o.get(k) or 0) if isinstance(o.get(k), (int, float)) else 0.0
                o["model"] = model
                return o
            except urllib.error.HTTPError as e:
                if e.code in (503, 429):
                    busy = busy or i == 0
                    last = RuntimeError("HTTP %s busy (%s)" % (e.code, model))
                elif not (last and "busy" in str(last)):
                    last = RuntimeError("HTTP %s %s" % (e.code, e.read()[:150].decode("utf8", "ignore")))
            except Exception as e:
                last = last or e
        raise last


def line(o):
    """One line for an alert: '🤖 AI 👀 WATCH 72: reason · buy > $4.20 stop $3.95' (+ what the guard overruled)."""
    if not o:
        return None
    icon = {"TAKE": "✅", "WATCH": "👀", "SKIP": "⛔"}.get(o["verdict"], "🤖")
    if o["verdict"] in ("TAKE", "WATCH") and o.get("trigger"):
        lvl = " · buy > $%.2f stop $%.2f" % (o["trigger"], o.get("stop") or 0)
    else:
        lvl = " · key $%.2f" % o["level"] if isinstance(o.get("level"), (int, float)) and o["level"] > 0 else ""
    seen = " (seen at $%.2f, %ds ago)" % (o["price"], time.time() - o["t"]) if o.get("price") and o.get("t") else ""
    ov = " [overruled: %s]" % o["overruled"] if o.get("overruled") else ""
    return "🤖 AI %s %s %d%s: %s%s%s\n   risk: %s" % (icon, o["verdict"], o["confidence"], seen, o.get("why", "")[:160], lvl, ov,
                                                   o.get("risk", "")[:80])
