"""
Phone / desktop notifications for Momentum Desk.

Channels (use any, or several at once; set them in .env):
  Telegram  TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID   (recommended: free, private, instant)
  ntfy      NTFY_TOPIC                              (no account: install the ntfy app, subscribe to the topic)
  Discord   DISCORD_WEBHOOK_URL

Sending happens on a background thread with retries, so a slow channel never delays the scanner.
"""
import json, time, queue, logging, threading, html, os
import urllib.request, urllib.error
from collections import deque, Counter
from datetime import datetime, timedelta

import config as C
import ai_judge

log = logging.getLogger("desk.alerts")
UA = "MomentumDesk/2.0"


def _post_json(url, payload, headers=None, timeout=15):
    data = json.dumps(payload).encode("utf-8")
    h = {"Content-Type": "application/json", "User-Agent": UA}
    h.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=h, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
        return json.loads(raw) if raw.strip().startswith(b"{") else {}


# ---------------------------------------------------------------- channels
class Telegram:
    name = "Telegram"

    def __init__(self, token, chat):
        self.token, self.chat = token, chat

    def send(self, m):
        text = "<b>%s</b>\n%s" % (html.escape(m["title"]), html.escape(m["body"]))
        if m.get("url"):
            text += '\n<a href="%s">Open the dashboard</a>' % html.escape(m["url"], quote=True)
        _post_json("https://api.telegram.org/bot%s/sendMessage" % self.token,
                   {"chat_id": self.chat, "text": text[:4000], "parse_mode": "HTML", "disable_web_page_preview": True,
                    "disable_notification": m["priority"] <= 2})


class Ntfy:
    name = "ntfy"

    def __init__(self, server, topic, token):
        self.server, self.topic, self.token = server, topic, token

    def send(self, m):
        p = {"topic": self.topic, "title": m["title"], "message": m["body"], "priority": m["priority"], "tags": m.get("tags") or []}
        if m.get("url"):
            p["click"] = m["url"]
        _post_json(self.server, p, {"Authorization": "Bearer " + self.token} if self.token else None)


class Discord:
    name = "Discord"

    def __init__(self, url):
        self.url = url

    def send(self, m):
        body = "**%s**\n%s" % (m["title"], m["body"])
        if m.get("url"):
            body += "\n<%s>" % m["url"]
        _post_json(self.url, {"content": body[:1900]})


class Notifier:
    def __init__(self):
        self.channels = []
        if C.TELEGRAM_TOKEN and C.TELEGRAM_CHAT:
            self.channels.append(Telegram(C.TELEGRAM_TOKEN, C.TELEGRAM_CHAT))
        if C.NTFY_TOPIC:
            self.channels.append(Ntfy(C.NTFY_SERVER, C.NTFY_TOPIC, C.NTFY_TOKEN))
        if C.DISCORD_WEBHOOK:
            self.channels.append(Discord(C.DISCORD_WEBHOOK))
        self.q = queue.Queue(maxsize=200)
        self.last_error = None
        threading.Thread(target=self._worker, daemon=True, name="notifier").start()

    @property
    def names(self):
        return [c.name for c in self.channels]

    def send(self, title, body, priority=3, tags=None, url=None):
        """priority: 1 min .. 5 urgent (ntfy scale; mapped for other channels)."""
        m = dict(title=title, body=body, priority=priority, tags=tags or [], url=url or (C.PUBLIC_URL or None))
        log.info("ALERT %s | %s", title, body.replace("\n", " | "))
        if not self.channels:
            return
        try:
            self.q.put_nowait(m)
        except queue.Full:
            log.warning("notification queue full, dropping: %s", title)

    def send_now(self, title, body):
        """Synchronous send used by --test-alert. Returns a list of (channel, error-or-None)."""
        m = dict(title=title, body=body, priority=3, tags=["white_check_mark"], url=C.PUBLIC_URL or None)
        out = []
        for ch in self.channels:
            try:
                ch.send(m); out.append((ch.name, None))
            except Exception as e:
                out.append((ch.name, _err(e)))
        return out

    def _worker(self):
        while True:
            m = self.q.get()
            for ch in self.channels:
                for attempt in range(3):
                    try:
                        ch.send(m)
                        break
                    except urllib.error.HTTPError as e:
                        wait = 2 ** attempt
                        if e.code == 429:
                            try:
                                wait = int(json.loads(e.read()).get("parameters", {}).get("retry_after", wait))
                            except Exception:
                                pass
                        elif 400 <= e.code < 500:
                            self.last_error = "%s: %s" % (ch.name, _err(e)); log.error("alert failed on %s", self.last_error)
                            break
                        time.sleep(min(wait, 30))
                    except Exception as e:
                        if attempt == 2:
                            self.last_error = "%s: %s" % (ch.name, _err(e)); log.error("alert failed on %s", self.last_error)
                        time.sleep(2 ** attempt)
            time.sleep(0.3)   # stay well under Telegram's rate limits


def _err(e):
    if isinstance(e, urllib.error.HTTPError):
        try:
            return "HTTP %s %s" % (e.code, e.read()[:200].decode("utf8", "ignore"))
        except Exception:
            return "HTTP %s" % e.code
    return str(e)[:200]


# ---------------------------------------------------------------- what to alert, and when
def usd(v):
    return "-" if v is None else "$%.2f" % v


def share_plan(s):
    """Shares to buy so that hitting the stop loses RISK_PCT of ACCOUNT_SIZE. None when no account size is set."""
    if not C.ACCOUNT_SIZE or not s.get("entry") or not s.get("stop"):
        return None
    per = s["entry"] - s["stop"]
    if per <= 0:
        return None
    risk = C.ACCOUNT_SIZE * C.RISK_PCT / 100
    sh = int(min(risk / per, C.ACCOUNT_SIZE / s["max_price"]))   # never more than the account can buy
    return dict(shares=sh, risk=sh * per, cost=sh * s["max_price"]) if sh > 0 else None


ALERTS_AI = [None]     # the running AIJudge, so the static alert builders can reach it


class AlertManager:
    """Turns scan results into a small number of useful notifications (no spam, no repeats after a restart)."""

    def __init__(self, notifier):
        self.n = notifier
        self.history = deque(maxlen=40)
        self.day = None
        self.sent = set()
        self.ready_seen = {}       # sym -> (trigger, consecutive scans)
        self.last_by_sym = {}      # sym -> (kind, trigger, time)
        self.armed = {}            # sym -> plan we alerted on, to warn if it fails
        self.stats = dict(ready=[], buy=[], failed=[])
        self.err_since = None
        self.err_sent = False
        self.ai = ai_judge.AIJudge()   # Gemini second opinion (off without GEMINI_API_KEY)
        ALERTS_AI[0] = self.ai
        self._load()

    # ---- persistence: alerts already sent today survive a restart
    def _load(self):
        try:
            with open(C.ALERT_STATE_FILE, encoding="utf-8") as f:
                st = json.load(f)
            if st.get("date") == datetime.now(C.NY).date().isoformat():
                self.day = datetime.now(C.NY).date()
                self.sent = set(st.get("sent", []))
                self.stats = st.get("stats", self.stats)
                self.history.extend(st.get("history", []))
        except FileNotFoundError:
            pass
        except Exception as e:
            log.warning("could not read alert state: %s", e)

    def _save(self):
        try:
            tmp = C.ALERT_STATE_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(dict(date=self.day.isoformat(), sent=sorted(self.sent), stats=self.stats, history=list(self.history)), f)
            os.replace(tmp, C.ALERT_STATE_FILE)
        except Exception as e:
            log.warning("could not save alert state: %s", e)

    def _new_day(self, d):
        if self.day != d:
            self.day, self.sent = d, set()
            self.ready_seen.clear(); self.last_by_sym.clear(); self.armed.clear()
            self.stats = dict(ready=[], buy=[], failed=[])
            self.blockers = {}       # sym -> [best % change, Counter of reasons] during the window: "why no BUY?"

    def _emit(self, key, kind, title, body, priority=3, tags=None):
        if key in self.sent:
            return False
        self.sent.add(key)
        self.history.appendleft(dict(t=datetime.now(C.NY).strftime("%H:%M"), kind=kind, title=title, body=body))
        self.n.send(title, body, priority, tags)
        self._save()
        return True

    # ---- public
    def startup(self):
        ch = ", ".join(self.n.names) or "none (dashboard only)"
        self.n.send("Momentum Desk is online",
                    "Mode: %s · data feed: %s\nAlerts: %s (%s)\nTrading window: %s-%s New York time." % (
                        "DEMO" if C.DEMO else "LIVE",
                        "synthetic" if C.DEMO else ("Yahoo full volume (Alpaca %s backup)" % C.FEED.upper()) if C.YAHOO_CANDLES else C.FEED.upper(), ch,
                        ("GET READY + BUY" if C.ALERT_LEVEL == "ready" else "BUY only") + (" + AI WATCH (Gemini)" if C.GEMINI_KEY and C.AI_WATCH_ALERTS else " + AI opinion" if C.GEMINI_KEY else ""),
                        C.TRADE_FROM.strftime("%H:%M"), C.TRADE_UNTIL.strftime("%H:%M")), priority=2, tags=["rocket"])

    def data_warning(self, now, text):
        """Once a day at most: the full-market candles stopped and the scanner fell back to the IEX sample."""
        self._new_day(now.date())
        self._emit(now.date().isoformat() + ":data_fallback", "market", "Data warning: on backup feed", text, 3, ["warning"])

    def on_error(self, now, err):
        if err:
            self.err_since = self.err_since or now
            if not self.err_sent and now - self.err_since > timedelta(minutes=5):
                self.err_sent = True
                self.n.send("Scanner problem", "No fresh data for 5+ minutes.\nError: %s" % err[:300], 4, ["warning"])
        else:
            if self.err_sent:
                self.n.send("Scanner recovered", "Data is flowing again.", 2, ["white_check_mark"])
            self.err_since, self.err_sent = None, False

    def on_scan(self, now, stocks, ms, mood):
        self._new_day(now.date())
        if C.ALERT_MARKET_EVENTS:
            self._schedule(now, ms, stocks, mood)
        self._stocks(now, stocks, mood)
        self._track_blockers(now, stocks, ms)
        try:
            self._ai(now, stocks, mood, ms)
        except Exception as e:
            log.warning("AI step failed: %s", e)      # entries only happen inside the window; trade exits are sent any time

    # ---- market schedule
    def _schedule(self, now, ms, stocks, mood):
        d = now.date().isoformat()
        today = ms.get("today")          # dict(open, close, win_start, win_end) as datetimes, or None if closed
        brief_at = datetime.combine(now.date(), C.BRIEF_AT, C.NY)
        if not today:
            if now.weekday() < 5 and brief_at <= now < brief_at + timedelta(hours=3) and not C.DEMO:
                self._emit(d + ":holiday", "market", "Market closed today", "US stock market holiday. No scanning today; enjoy the day off.", 2, ["calendar"])
            return
        mood_txt = ("\n" + mood["text"]) if mood else ""
        if brief_at <= now < min(today["open"], brief_at + timedelta(hours=3)):
            movers = [s for s in stocks if s["chg"] >= 10][:5]
            lines = ["%s %+.0f%% · %s" % (s["sym"], s["chg"], s["why"]) for s in movers] or ["No big gappers yet."]
            early = "\nEarly close today at %s New York time." % today["close"].strftime("%H:%M") if today["close"].hour < 16 else ""
            self._emit(d + ":brief", "market", "Morning brief: market opens at %s NY" % today["open"].strftime("%H:%M"),
                       "Top gappers so far:\n" + "\n".join(lines) + mood_txt + early +
                       "\nTrading window: %s-%s NY." % (today["win_start"].strftime("%H:%M"), today["win_end"].strftime("%H:%M")), 3, ["sunrise"])
        if today["open"] - timedelta(minutes=5) <= now < today["open"]:
            self._emit(d + ":open_soon", "market", "Market opens in 5 minutes", "Get your broker ready. Alerts will arrive here." + mood_txt, 3, ["bell"])
        if today["win_start"] <= now < today["win_start"] + timedelta(minutes=10):
            self._emit(d + ":window_open", "market", "Trading window is OPEN",
                       "Best hours for momentum: until %s NY.\nRules: stop before you buy, ~1%% risk per trade, stop after 3 losses." %
                       today["win_end"].strftime("%H:%M"), 3, ["green_circle"])
        if today["win_end"] <= now < today["win_end"] + timedelta(minutes=30):
            st = self.stats
            body = "Today: %d GET READY, %d BUY, %d AI WATCH, %d cancelled plans." % (len(st["ready"]), len(st["buy"]), len(st.get("watch", [])), len(st["failed"]))
            ts = getattr(self, "trades", None)
            if ts and ts.get("list"):
                body += "\nScoreboard: %d wins, %d losses, total %+.1fR" % (ts["wins"], ts["losses"], ts["r"])
                body += "\n" + "\n".join("%s %s %+.1fR" % (t["sym"], t["result"] or "open", t["r"] or 0) for t in ts["list"][:8])
            if not st["buy"]:
                body += self._why_quiet()
            body += "\nMomentum usually fades now. Review your trades and the signals log."
            self._emit(d + ":window_close", "market", "Trading window closed", body, 2, ["checkered_flag"])

    def _track_blockers(self, now, stocks, ms):
        """During the window, remember each mover's biggest % gain and what kept it from a BUY."""
        today = (ms or {}).get("today")
        if not today or not (today["win_start"] <= now < today["win_end"]):
            return
        bl = getattr(self, "blockers", None)
        if bl is None:
            bl = self.blockers = {}
        for s in stocks:
            chg = s.get("chg")
            if chg is None or chg < 5:
                continue
            e = bl.setdefault(s["sym"], [chg, Counter()])
            e[0] = max(e[0], chg)
            e[1][s.get("reason") or s.get("signal") or "?"] += 1

    # ---- AI second opinion + "WATCH this stock" alerts
    def _ai(self, now, stocks, mood, ms):
        if not self.ai.enabled:
            return
        today = (ms or {}).get("today")
        if not today or not (today["win_start"] - timedelta(minutes=5) <= now < today["win_end"]):
            return
        hard = ("offering / dilution news", "SEC offering prospectus filed in the last 10 days")
        cands = [s for s in stocks if (s.get("chg") or 0) >= C.AI_MIN_CHG and 1.5 <= (s.get("price") or 0) <= 25
                 and not any(b in hard for b in s.get("blocks") or []) and (s.get("float_m") is None or s["float_m"] <= 50)]
        cands.sort(key=lambda s: -(s.get("chg") or 0))
        cands = cands[:5]
        for s in stocks:          # a stock with a live plan always gets a fresh opinion for its alert
            if s.get("entry") and s not in cands:
                cands.append(s)
        for s in cands:          # a fresh BUY gets a fresh look right away (the price just broke out)
            o = self.ai.get(s["sym"])
            self.ai.request(s, mood, force=s.get("signal") in ("BUY NOW", "BUY HALF") and (not o or o["t"] < (s.get("fired") or 0)))
        if not C.AI_WATCH_ALERTS or not (today["win_start"] <= now < today["win_end"]):
            return
        d = now.date().isoformat()
        watched = self.stats.setdefault("watch", [])
        for s in cands:
            o = self.ai.get(s["sym"], max_age=240)
            if not o or o["verdict"] not in ("TAKE", "WATCH") or o["confidence"] < C.AI_WATCH_MIN:
                continue
            if len(watched) >= C.AI_MAX_WATCH or s["sym"] in watched or s["sym"] in self.stats["buy"]:
                continue
            if o.get("price") and abs(s["price"] / o["price"] - 1) > 0.04:
                continue          # the price moved away since the AI looked: wait for a fresh opinion
            if o.get("overruled") or ai_judge.hard_blocks(s):
                continue          # the bot's hard rules say no: an AI "watch" would only be noise
            trig = o.get("trigger") or 0
            if not trig or s["price"] > trig * 1.02 or (s.get("vwap") and trig < s["vwap"]):
                continue          # no concrete level, already ran past it, or the "level" is still under VWAP
            if self._emit("%s:%s:watch" % (d, s["sym"]), "ready", self._watch_title(s, o), self._watch_body(s, o), 4, ["eyes"]):
                watched.append(s["sym"])

    @staticmethod
    def _watch_title(s, o):
        return "%s %s %s · buy > %s · stop %s · AI %d" % ("✅ TARGET" if o["verdict"] == "TAKE" else "👀 WATCH", s["sym"],
                                                         usd(s["price"]), usd(o["trigger"]), usd(o.get("stop")), o["confidence"])

    @staticmethod
    def _watch_body(s, o):
        L = ["Only if it breaks %s. Stop %s (-%.1f%%). Not above it = no trade." % (
                 usd(o["trigger"]), usd(o.get("stop")), 100 * (o["trigger"] - (o.get("stop") or 0)) / o["trigger"]),
             o.get("why", "")[:200], "Risk: " + o.get("risk", "")[:100]]
        if s.get("conviction") is not None:
            L.append("Bot conviction %d/100 (%s)" % (s["conviction"], (s.get("verdict") or {}).get("level", "?")))
        if s.get("entry"):
            L.append("Bot plan: %s · entry %s · stop %s · target %s" % (s.get("setup") or "", usd(s["entry"]), usd(s["stop"]), usd(s["target"])))
        else:
            L.append("Bot: %s (%s)" % (s.get("signal"), (s.get("reason") or "")[:70]))
        fm = s.get("float_m")
        L.append(" · ".join(x for x in ("RVOL %.0fx" % s["rvol"] if s.get("rvol") else "",
                                         ("Float %.1fM" % fm) if fm is not None else "Float ?",
                                         "VWAP %s" % usd(s["vwap"]) if s.get("vwap") else "",
                                         "HOD %s" % usd(s["hod"]) if s.get("hod") else "") if x))
        if s.get("news"):
            L.append("📰 " + s["news"][0]["h"][:90])
        L.append("AI opinion, not a signal: you decide, stop before you buy.")
        return "\n".join(L)

    def _why_quiet(self):
        """No BUY today: say what stopped the day's biggest movers, so a quiet day is explained, not a mystery."""
        bl = getattr(self, "blockers", None) or {}
        top = sorted(bl.items(), key=lambda kv: -kv[1][0])[:5]
        if not top:
            return "\nWhy no BUY: no stock was up 5%+ during the window (quiet market, or the scanner had no data)."
        lines = ["%s %+.0f%%: %s" % (sym, chg, str(c.most_common(1)[0][0])[:70]) for sym, (chg, c) in top]
        return "\nWhy no BUY (biggest movers, main blocker):\n" + "\n".join(lines)

    # ---- stock signals
    def _stocks(self, now, stocks, mood):
        d = now.date().isoformat()
        seen = set()
        for s in stocks:
            sym, sig = s["sym"], s["signal"]
            seen.add(sym)
            tr = s.get("trade")
            if tr:
                self.armed.pop(sym, None)
                self._trade_events(d, s, tr)
            # a GET READY plan that broke down before triggering: nobody bought, just cancel the order
            a = self.armed.get(sym)
            if a and s["price"] < a["stop"]:
                self.armed.pop(sym, None)
                self.stats["failed"].append(sym)
                self._emit("%s:%s:cancel:%s" % (d, sym, a["trigger"]), "fail", "CANCEL PLAN · %s %s" % (sym, usd(s["price"])),
                           "Broke %s before triggering. Cancel the buy order." % usd(a["stop"]), 3, ["x"])
                continue
            if not s.get("entry"):
                self.ready_seen.pop(sym, None)
                continue
            last = self.last_by_sym.get(sym)
            if sig in ("BUY NOW", "BUY HALF") and tr:
                if self._emit("%s:%s:buy:%s" % (d, sym, tr["id"]), "buy", self._title(s), self._body(s, mood), 5, ["green_circle", "moneybag"]):
                    self.last_by_sym[sym] = ("buy", s["entry"], time.time())
                    self.stats["buy"].append(sym)
            elif sig == "GET READY" and C.ALERT_LEVEL == "ready" and s["score"] >= C.ALERT_MIN_SCORE:
                trig, n = self.ready_seen.get(sym, (None, 0))
                n = n + 1 if trig == s["trigger"] else 1
                self.ready_seen[sym] = (s["trigger"], n)
                if n < 2:
                    continue          # must hold for 2 scans in a row: filters flicker
                if last and time.time() - last[2] < 600 and abs(s["trigger"] - last[1]) / last[1] < 0.02:
                    continue          # same idea alerted in the last 10 minutes
                if self._emit("%s:%s:ready:%s" % (d, sym, s["trigger"]), "ready", self._title(s), self._body(s, mood), 4, ["yellow_circle"]):
                    self.last_by_sym[sym] = ("ready", s["trigger"], time.time())
                    self.armed[sym] = dict(stop=s["stop"], trigger=s["trigger"])
                    self.stats["ready"].append(sym)
            else:
                self.ready_seen.pop(sym, None)
        for sym in list(self.ready_seen):
            if sym not in seen:
                self.ready_seen.pop(sym, None)

    def _trade_events(self, d, s, tr):
        """Follow-up alerts for a BUY we sent: sell half, exit, target. Each is sent once."""
        sym, k = tr["sym"], "%s:%s:%s" % (d, tr["sym"], tr["id"])
        if tr.get("half"):
            self._emit(k + ":half", "trade", "💰 SELL HALF · %s %s" % (sym, usd(tr["half_price"])),
                       "+1R hit. Sell ½ · stop → %s (breakeven) · rest → %s" % (
                           usd(tr["entry"]), usd(tr["target"])), 5, ["moneybag"])
        if tr.get("closed"):
            win = tr["result"] == "WIN"
            title = ("✅ TARGET HIT · %s" if "target" in (tr["why"] or "") else "🔴 EXIT NOW · %s") % sym
            if tr["result"] == "BREAKEVEN":
                title = "⚪ EXIT · %s (breakeven)" % sym
            self._emit(k + ":close", "trade", title,
                       "%s ~%s · %s\n%s %+.1fR%s" % (
                           "Sell rest" if tr.get("half") else "Sell all", usd(tr["exit"]), tr["why"], tr["result"], tr["r"],
                           "" if win else " · no re-entry today"), 5, ["checkered_flag" if win else "red_circle"])

    @staticmethod
    def _title(s):
        """Everything needed to act fits in the lock-screen title: side, symbol, entry, max."""
        if s["signal"] == "GET READY":
            return "🟡 READY %s · trigger %s" % (s["sym"], usd(s.get("trigger") or s["entry"]))
        size = " ½ SIZE" if s["signal"] == "BUY HALF" else ""
        return "🟢 BUY%s %s %s · max %s" % (size, s["sym"], usd(s["entry"]), usd(s["max_price"]))

    @staticmethod
    def _body(s, mood):
        e, st, tg = s["entry"], s["stop"], s["target"]
        r = e - st if e and st else 0
        L = ["Stop %s (-%.1f%%) · ½ %s · Tgt %s%s" % (
            usd(st), 100 * r / e if e else 0, usd(e + r), usd(tg), " (%.1fR)" % ((tg - e) / r) if tg and r > 0 else "")]
        fm = s.get("float_m")
        L.append(" · ".join(x for x in (
            "%s %d" % (s.get("pillar_grade", "?"), s.get("pillar_score", 0)), s.get("setup") or "",
            "RVOL %.0fx" % s["rvol"] if s.get("rvol") else "",
            ("Float %.2fM" if fm < 1 else "Float %.1fM") % fm if fm is not None else "Float ?",
            "%+.0f%%" % s["chg"] if s.get("chg") is not None else "") if x))
        v = s.get("verdict") or {}
        if v.get("score") is not None:
            L.append("🎯 Conviction %d/100 %s · %s size%s" % (v["score"], v["level"], v["size"].upper(),
                     " · cancel below %s by %s NY" % (usd(v["cancel_below"]), v["expires"]) if s["signal"] == "GET READY" and v.get("expires") else ""))
            if v.get("yes") or v.get("no"):
                L.append(" · ".join(["✔ " + y for y in v.get("yes", [])[:2]] + ["✖ " + n for n in v.get("no", [])[:2]]))
        rec, bt, parts = s.get("setup_rec"), s.get("bt"), []
        if bt and bt.get("n"):
            parts.append("Backtest %s: %d trades · %d%% win · %+.2fR avg%s" % (
                bt["label"], bt["n"], round(100 * bt["w"] / bt["n"]), bt["avg"], " (small sample)" if bt.get("thin") else ""))
        if rec and rec.get("n"):
            parts.append("Live %dW/%dL %+.1fR" % (rec["w"], rec["n"] - rec["w"], rec["r"]))
        if parts:
            L.append("📊 " + " · ".join(parts))
        warn = [t[1] for t in s.get("tips") or [] if t[0] in ("bad", "warn")][:2]
        if warn:
            L.append("⚠ " + " · ".join(warn))
        if s.get("exec_line"):
            L.append("💧 " + s["exec_line"])
        if s.get("book_line"):
            L.append("L2: " + s["book_line"])
        o = ALERTS_AI[0] and ALERTS_AI[0].get(s["sym"], max_age=300)
        ai = ai_judge.line(o)
        if ai:
            agree = {"TAKE": "Bot + AI AGREE", "WATCH": "AI wants the break first", "SKIP": "AI DISAGREES (bot rules decide)"}.get(o["verdict"])
            L.append(ai + ("\n   " + agree if agree else ""))
        if s.get("news"):
            L.append("📰 " + s["news"][0]["h"][:90])
        if s.get("fired") and s["signal"] != "GET READY":
            now = time.time()
            L.append("⏱ broke %s · sent %s (+%ds) · %s" % (
                datetime.fromtimestamp(s["fired"], C.NY).strftime("%H:%M:%S"),
                datetime.fromtimestamp(now, C.NY).strftime("%H:%M:%S"), max(0, round(now - s["fired"])),
                "Schwab live tape" if s.get("px_src") == "schwab" else "polled"))
        return "\n".join(L)
