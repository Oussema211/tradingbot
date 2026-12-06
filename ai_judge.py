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

SYSTEM = """You are an experienced small-cap momentum day trader (Ross Cameron style: 5 pillars = price $2-20,
float under 20M, relative volume 5x+, a real catalyst, up big today; entries on the first pullback / micro pullback /
bull flag breakout above VWAP, stop under the pullback low, target 2R; avoid dilution, offerings, big floats,
stocks below VWAP, extended stocks far above the 9 EMA, late-morning fades, lower highs).
You get one stock's live snapshot. Judge it like you would on your own screen, in plain simple English
(the reader is not a native English speaker). Be decisive and honest:
- TAKE: an A-quality target RIGHT NOW (clear setup, tight stop, room to run). Rare.
- WATCH: in play and worth watching; say the exact level that turns it into a trade.
- SKIP: not worth the risk (say the main reason).
confidence = how sure you are (0-100). Never invent news or numbers that are not in the snapshot."""

SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "verdict": {"type": "STRING", "enum": ["TAKE", "WATCH", "SKIP"]},
        "confidence": {"type": "INTEGER"},
        "why": {"type": "STRING", "description": "one short sentence, max 25 words"},
        "level": {"type": "NUMBER", "description": "the next price that matters (break = go / lose = done)"},
        "risk": {"type": "STRING", "description": "main risk, max 12 words"},
    },
    "required": ["verdict", "confidence", "why", "level", "risk"],
}


def snapshot(s, mood=None):
    """The compact picture the AI sees (numbers only, a few hundred tokens)."""
    c = s.get("candles") or []
    candles = [[datetime.fromtimestamp(b[0] / 1000, C.NY).strftime("%H:%M"), b[1], b[2], b[3], b[4], b[5]] for b in c[-30:]]
    return {
        "time_ny": datetime.now(C.NY).strftime("%H:%M"),
        "symbol": s["sym"], "price": s.get("price"), "change_pct_today": s.get("chg"), "high_of_day": s.get("hod"),
        "relative_volume": s.get("rvol"), "float_millions": s.get("float_m"), "vwap": s.get("vwap"), "ema9_1min": s.get("ema9"),
        "pillars": "%s %s/100" % (s.get("pillar_grade"), s.get("pillar_score")),
        "bot_signal": s.get("signal"), "bot_reason": s.get("reason"),
        "bot_plan": {"setup": s.get("setup"), "entry": s.get("entry"), "stop": s.get("stop"), "target": s.get("target")}
        if s.get("entry") else None,
        "next_resistance": s.get("next_res"), "next_support": s.get("next_sup"),
        "rules": [[x[0], x[1], x[3]] for x in (s.get("checks") or [])],
        "headlines": [n.get("h") for n in (s.get("news") or [])[:3]],
        "news_kind": s.get("news_kind"),
        "sec_flags": [f[1] for f in (s.get("sec_flags") or [])],
        "market_mood": (mood or {}).get("text") or None,
        "candles_1min_[time,o,h,l,c,vol]": candles,
    }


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
            try:
                o = self._ask(snap)
                o.update(t=time.time(), price=snap["price"])
                with self.lock:
                    self.ops[sym] = o
                    self.calls += 1
                self.last_error = None
            except Exception as e:
                self.last_error = "%s: %s" % (sym, e)
                log.warning("AI opinion failed for %s: %s", sym, e)

    def _ask(self, snap):
        body = {
            "systemInstruction": {"parts": [{"text": SYSTEM}]},
            "contents": [{"role": "user", "parts": [{"text": json.dumps(snap, separators=(",", ":"))}]}],
            "generationConfig": {"temperature": 0.2, "responseMimeType": "application/json", "responseSchema": SCHEMA},
        }
        last = None
        for model in (self.model, "gemini-2.5-flash-lite"):     # fall back to the lighter model if the main one fails
            try:
                req = urllib.request.Request(API % model, data=json.dumps(body).encode(),
                                             headers={"x-goog-api-key": self.key, "Content-Type": "application/json"})
                with urllib.request.urlopen(req, timeout=C.AI_TIMEOUT) as r:
                    j = json.loads(r.read())
                txt = j["candidates"][0]["content"]["parts"][0]["text"]
                o = json.loads(txt)
                o["verdict"] = str(o.get("verdict", "SKIP")).upper()
                o["confidence"] = max(0, min(100, int(o.get("confidence") or 0)))
                o["model"] = model
                return o
            except urllib.error.HTTPError as e:
                last = RuntimeError("HTTP %s %s" % (e.code, e.read()[:150].decode("utf8", "ignore")))
            except Exception as e:
                last = e
        raise last


def line(o):
    """One line for an alert: '🤖 AI WATCH 72 · reason · key $4.20 · risk: ...'"""
    if not o:
        return None
    icon = {"TAKE": "✅", "WATCH": "👀", "SKIP": "⛔"}.get(o["verdict"], "🤖")
    lvl = " · key $%.2f" % o["level"] if isinstance(o.get("level"), (int, float)) and o["level"] > 0 else ""
    seen = " (seen at $%.2f, %ds ago)" % (o["price"], time.time() - o["t"]) if o.get("price") and o.get("t") else ""
    return "🤖 AI %s %s %d%s: %s%s\n   risk: %s" % (icon, o["verdict"], o["confidence"], seen, o.get("why", "")[:160], lvl,
                                                 o.get("risk", "")[:80])
