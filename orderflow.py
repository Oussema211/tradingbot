"""
FREE real-time ORDER FLOW for Momentum Desk: the tape (time & sales) read like a trader, used where Level 2 would be.

WHY
  Real Level 2 (Nasdaq TotalView) is sold by the exchanges; no free feed exists for a bot. But most of what a trader reads
  on Level 2 shows up in the TRADES themselves, and trades can't be faked (orders on a book can be posted and pulled):
    * Who is in control:  each print is classified BUY (hit the ask / uptick) or SELL (hit the bid / downtick).
    * Hidden sellers / buyers (absorption): heavy volume at one price while the price refuses to move through it.
    * Urgency:  tape speed (prints per minute vs the minutes before) and big prints.
    * Spread:   the live IEX best bid / ask (a ceiling on the real spread, shown for information).

DATA  Alpaca real-time websocket, included free with the Alpaca key you already have (ALPACA_FEED=iex: IEX trades and
      quotes; sip if you pay for it). Free plan limits: 1 connection, 30 symbols. IEX is a SAMPLE of the market (a few %
      of volume), so the buy/sell balance is an estimate; every reading says how many prints it is based on and refuses to
      judge when the tape is too thin.

Same interface as level2.Level2 (enabled, watch, start, read, quote, public_status, on_tick), so the scanner, checklist,
dashboard and AI use it with no other change. It is used only when Schwab Level 2 is not set up.
"""
import json, time, socket, logging, threading
from collections import deque

import config as C
from level2 import WS, SchwabAuth

log = logging.getLogger("desk.flow")
KEEP_S = 600          # tape memory per stock
STALE_S = 90          # no print for this long = no fresh reading (thin stocks print less often on IEX)
MIN_PRINTS = 15       # fewer prints than this in 3 minutes = too thin to judge


class OrderFlow:
    flow = True

    def __init__(self, key, secret, feed="iex"):
        self.key, self.secret, self.feed = key, secret, feed if feed in ("iex", "sip") else "iex"
        self.auth = SchwabAuth()            # unconfigured: keeps the scanner's Schwab login code paths harmless
        self.lock = threading.RLock()
        self.q, self.tape, self.side_prev = {}, {}, {}
        self.want, self.subbed = [], set()
        self.cap = int(C.FLOW_MAX_SYMBOLS)   # shrinks by itself if the free plan says "symbol limit exceeded"
        self.status, self.err, self.last_msg, self.n_msgs = "off", None, 0, 0
        self.on_tick = None

    # ---------------------------------------------------------------- public (same as Level2)
    @property
    def enabled(self):
        return bool(self.key and self.secret)

    def public_status(self):
        live = self.status == "live" and time.time() - self.last_msg < 120
        return dict(enabled=self.enabled, flow=True, demo=False, configured=False, logged_in=False, days_left=0,
                    status=self.status, error=self.err, live=live, symbols=len(self.subbed), feed=self.feed)

    def watch(self, syms):
        with self.lock:
            self.want = list(dict.fromkeys(s for s in syms if s))[:self.cap]

    def start(self, stop_event, notifier=None):
        self.stop = stop_event
        if self.enabled:
            threading.Thread(target=self._run, daemon=True, name="orderflow").start()

    def quote(self, sym):
        # The IEX quote is only a CEILING on the real spread: never hand it to the scanner as a "real" quote
        # (a real quote can hard-block a trade). The scanner already reads the IEX quote on its own.
        return None

    def demo_prices(self, px):
        pass

    # ---------------------------------------------------------------- stream
    def _run(self):
        backoff = 2
        while not self.stop.is_set():
            try:
                self._session()
                backoff = 2
            except Exception as e:
                self.status, self.err = "reconnecting", str(e)[:160]
                log.warning("Order flow stream: %s (retry in %d s)", self.err, backoff)
            with self.lock:
                self.subbed = set()
            self.stop.wait(backoff)
            backoff = min(backoff * 2, 60)

    def _session(self):
        ws = WS("wss://stream.data.alpaca.markets/v2/%s" % self.feed, timeout=15)
        try:
            ws.settimeout(15)
            self._handle(ws.recv())                                  # "connected"
            ws.send(json.dumps({"action": "auth", "key": self.key, "secret": self.secret}))
            self._handle(ws.recv())                                  # "authenticated" or error
            if self.status != "auth":
                raise ConnectionError(self.err or "Alpaca stream login failed")
            self.status, self.err = "live", None
            log.info("Order flow: live tape from Alpaca (%s feed, free).", self.feed.upper())
            ws.settimeout(1)
            last_sync = 0
            while not self.stop.is_set():
                if time.time() - last_sync >= 1:
                    self._sync(ws)
                    last_sync = time.time()
                try:
                    self._handle(ws.recv())
                except socket.timeout:
                    continue
        finally:
            ws.close()

    def _sync(self, ws):
        with self.lock:
            want = set(self.want)
            add, drop = sorted(want - self.subbed), sorted(self.subbed - want)
        if drop:
            ws.send(json.dumps({"action": "unsubscribe", "trades": drop, "quotes": drop}))
        if add:
            ws.send(json.dumps({"action": "subscribe", "trades": add, "quotes": add}))
        if add or drop:
            with self.lock:
                self.subbed = want

    def _handle(self, raw):
        try:
            msgs = json.loads(raw)
        except ValueError:
            return
        now = time.time()
        self.last_msg = now
        for m in msgs if isinstance(msgs, list) else [msgs]:
            t = m.get("T")
            if t == "t":
                self._trade(m["S"], float(m["p"]), int(m.get("s") or 0), now)
            elif t == "q":
                with self.lock:
                    self.q[m["S"]] = dict(bp=m.get("bp") or 0, bs=m.get("bs") or 0, ap=m.get("ap") or 0,
                                          as_=m.get("as") or 0, t=now)
            elif t == "success" and m.get("msg") == "authenticated":
                self.status = "auth"
            elif t == "error":
                self.err = "Alpaca stream error %s: %s" % (m.get("code"), m.get("msg"))
                if m.get("code") in (402, 404, 406, 409):      # auth failed / not allowed / connection limit
                    raise ConnectionError(self.err)
                if m.get("code") == 405:      # symbol limit: the subscribe was refused, so the tape was silently dead.
                    with self.lock:           # Watch fewer symbols and reconnect clean (the best stocks come first).
                        self.cap = max(5, int(min(self.cap, len(self.want) or self.cap) * 0.6))
                        self.want = self.want[:self.cap]
                    raise ConnectionError(self.err + " -> now watching the top %d" % self.cap)
                log.warning(self.err)
            elif t == "subscription":
                with self.lock:
                    self.subbed = set(m.get("trades") or [])

    def _trade(self, sym, p, size, now):
        if p <= 0 or size <= 0:
            return
        with self.lock:
            q = self.q.get(sym)
            tp = self.tape.setdefault(sym, deque(maxlen=20000))
            prev = tp[-1][1] if tp else None
            side = 0
            if q and now - q["t"] < 5 and q["bp"] and q["ap"] and q["ap"] > q["bp"]:
                if p >= q["ap"]:
                    side = 1
                elif p <= q["bp"]:
                    side = -1
                else:
                    mid = (q["bp"] + q["ap"]) / 2
                    side = 1 if p > mid else -1 if p < mid else 0
            if side == 0 and prev is not None:                       # tick rule
                side = 1 if p > prev else -1 if p < prev else self.side_prev.get(sym, 0)
            self.side_prev[sym] = side
            tp.append((now, p, size, side))
            while tp and now - tp[0][0] > KEEP_S:
                tp.popleft()
        cb = self.on_tick
        if cb:
            try:
                cb(sym, p)
            except Exception:
                log.exception("on_tick failed")

    # ---------------------------------------------------------------- reading
    def read(self, sym, ctx=None):
        ctx = ctx or {}
        st = self.public_status()
        with self.lock:
            tp = list(self.tape.get(sym) or [])
            q = dict(self.q.get(sym) or {})
        if not tp:
            why = ("No prints yet for %s on the %s tape." % (sym, self.feed.upper())) if st["live"] else \
                  "The free order-flow stream is not connected%s." % (": " + st["error"] if st["error"] else "")
            return dict(ok=False, sym=sym, status=st, why=why, flow=True)
        now = time.time()
        age = now - tp[-1][0]
        u = lambda v: "$%.2f" % v if v is not None and v >= 1 else ("$%.4f" % v if v is not None else "-")
        sh = lambda n: "{:,}".format(int(n))
        win = lambda a, b=0: [x for x in tp if b <= now - x[0] < a]
        t60, t180, t_prev = win(60), win(180), win(300, 60)
        vol = lambda L, sd: sum(x[2] for x in L if x[3] == sd)
        b60, s60, b180, s180 = vol(t60, 1), vol(t60, -1), vol(t180, 1), vol(t180, -1)
        ratio = lambda b, s: (b / s) if s else (9.9 if b else None)
        r60, r180 = ratio(b60, s60), ratio(b180, s180)
        n60, n180 = len(t60), len(t180)
        base = len(t_prev) / 4.0
        speed = (n60 / base) if base >= 2 else None
        sizes = sorted(x[2] for x in tp)
        med = sizes[len(sizes) // 2] if sizes else 100
        big_min = max(10 * med, 1000)
        bigs = [x for x in t180 if x[2] >= big_min]
        thin = n180 < MIN_PRINTS
        fresh = age <= STALE_S
        last = tp[-1][1]
        bid, ask = (q.get("bp") or None), (q.get("ap") or None)
        qfresh = bool(q) and now - q.get("t", 0) < 30 and bid and ask and ask > bid
        spread = (ask - bid) if qfresh else None
        spread_pct = spread / ((ask + bid) / 2) * 100 if spread else None

        # absorption: heavy volume at the extreme of the last 3 minutes while price refuses to go through it
        cap = sup = None
        if not thin:
            v180 = sum(x[2] for x in t180) or 1
            hi, lo = max(x[1] for x in t180), min(x[1] for x in t180)
            band = max(0.003 * last, 0.01)
            at_hi = [x for x in t180 if x[1] >= hi - band]
            at_lo = [x for x in t180 if x[1] <= lo + band]
            first_hi = min(x[0] for x in t180 if x[1] >= hi - 1e-9)
            first_lo = min(x[0] for x in t180 if x[1] <= lo + 1e-9)
            vh, vl = sum(x[2] for x in at_hi), sum(x[2] for x in at_lo)
            bh, sl = sum(x[2] for x in at_hi if x[3] == 1), sum(x[2] for x in at_lo if x[3] == -1)
            if hi > lo and vh >= 0.30 * v180 and bh >= 0.6 * vh and now - first_hi > 45 and last <= hi:
                cap = (hi, vh)
            if hi > lo and vl >= 0.30 * v180 and sl >= 0.6 * vl and now - first_lo > 45 and last >= lo:
                sup = (lo, vl)

        entry, stop, mx, t1 = ctx.get("entry"), ctx.get("stop"), ctx.get("max_price"), ctx.get("t1")
        R = []
        basis = "%d prints in 3 min on %s" % (n180, self.feed.upper())
        if thin:
            R.append(["warn", "Tape too thin to judge (%s)" % basis,
                      "Too few trades on the free feed for a reliable read. The checklist ignores order flow for this stock."])
        else:
            if r60 is not None and r60 >= 1.5:
                R.append(["good", "Buyers in control: %.1fx sellers (1 min)" % r60,
                          "%s shares bought at the ask vs %s sold at the bid in the last minute. Buyers are paying up." % (sh(b60), sh(s60))])
            elif r60 is not None and r60 <= 0.67:
                R.append(["bad", "Sellers in control: buyers only %.1fx (1 min)" % r60,
                          "%s shares sold at the bid vs %s bought at the ask. Sellers are hitting bids: breakouts fail in this tape." % (sh(s60), sh(b60))])
            else:
                R.append(["info", "Balanced tape (1 min: %s)" % ("%.1fx" % r60 if r60 is not None else "n/a"),
                          "Neither side is pushing. Wait for buyers to take over before a breakout."])
            if r180 is not None:
                R.append(["good" if r180 >= 1.3 else "bad" if r180 <= 0.75 else "info", "3-minute balance: buyers %.1fx sellers" % r180,
                          "%s bought vs %s sold over 3 minutes (%s)." % (sh(b180), sh(s180), basis)])
            if speed is not None and speed >= 2:
                R.append(["good" if (r60 or 0) >= 1 else "warn", "Tape speeding up (%.1fx)" % speed,
                          "%d prints in the last minute vs %.0f a minute before. Something is happening: %s." % (
                              n60, base, "buyers are rushing in" if (r60 or 0) >= 1 else "check who is doing the selling")])
            elif speed is not None and speed <= 0.5:
                R.append(["warn", "Tape slowing down (%.1fx)" % speed, "Interest is fading. Breakouts without a crowd usually fail."])
            if bigs:
                bb_ = sum(x[2] for x in bigs if x[3] == 1); bs_ = sum(x[2] for x in bigs if x[3] == -1)
                R.append(["good" if bb_ > bs_ else "bad" if bs_ > bb_ else "info",
                          "Big prints (%d of %s+ shares)" % (len(bigs), sh(big_min)),
                          "%s shares bought vs %s sold in large blocks (3 min). Size shows where the money is going." % (sh(bb_), sh(bs_))])
            if cap:
                R.append(["bad", "Hidden seller at %s (absorption)" % u(cap[0]),
                          "%s shares traded near %s, mostly buyers lifting, yet price can't get through. A seller is refilling there." % (sh(cap[1]), u(cap[0]))])
            if sup:
                R.append(["good", "Hidden buyer at %s (support)" % u(sup[0]),
                          "%s shares traded near %s, mostly sellers hitting, yet price holds above. A buyer is absorbing there." % (sh(sup[1]), u(sup[0]))])
        if spread_pct is not None:
            R.append(["info", "IEX spread %s (%.2f%%)" % (u(spread), spread_pct),
                      "The IEX best bid/ask. The real full-market spread is never wider than this, often tighter."])

        # relative to the plan
        cap_block = bool(cap and entry and entry * 0.99 <= cap[0] <= (t1 or entry * 1.05))
        if cap_block:
            R.append(["bad", "Seller capping right at your entry zone (%s)" % u(cap[0]),
                      "The breakout has to eat this hidden seller. Wait until prints go through %s with buyers in control." % u(cap[0])])
        if entry and last >= entry and not thin and not cap and (r60 or 0) >= 1.5:
            R.append(["good", "Breakout has real buying behind it",
                      "Price is over the trigger %s and buyers lead the tape %.1fx. That's what a working breakout looks like." % (u(entry), r60)])

        P = []
        if cap:
            P.append(["ok", "If prints go through %s with buyers leading" % u(cap[0]),
                      "The hidden seller is done: expect a fast move as everyone waiting buys at once."])
            P.append(["warn", "If it keeps stalling at %s" % u(cap[0]), "The seller keeps refilling. Breakouts into it fail: wait or skip."])
        if sup:
            P.append(["ok", "If dips keep holding %s" % u(sup[0]), "Support is real: a bounce there is a lower-risk entry, stop just under it."])
            P.append(["bad", "If %s breaks on selling" % u(sup[0]), "The buyer gave up: expect a fast drop."])
        P.append(["ok", "If buyers stay 1.5x+ and the tape speeds up", "Momentum is building: the breakout over the trigger has a good chance to hold."])
        P.append(["bad", "If sellers take over (buyers under 0.7x)", "Don't buy breakouts in this tape. If you're in, tighten up."])
        if stop:
            P.append(["bad", "If it trades under %s (your stop)" % u(stop), "The setup is wrong. Exit or don't enter."])

        score = 0
        if not thin:
            score += 1 if (r60 or 0) >= 1.5 else -1 if r60 is not None and r60 <= 0.67 else 0
            score += 1 if (r180 or 0) >= 1.3 else -1 if r180 is not None and r180 <= 0.75 else 0
            score += 1 if sup else 0
            score -= 4 if cap_block else 1 if cap else 0
            score += 1 if speed and speed >= 2 and (r60 or 0) >= 1 else 0
        tone = "warn" if thin else "good" if score >= 1 else "bad" if score <= -1 else "warn"
        headline = {"good": "Tape favors buyers", "bad": "Tape favors sellers", "warn": "Tape is neutral"}[tone] if not thin else "Tape too thin to read"
        reasons = [r[1] for r in R if r[0] == tone][:2] if tone in ("good", "bad") else []
        against = (not thin) and ((r60 is not None and r60 <= 0.67) or cap_block)
        why_txt = "; ".join(x for x in ["sellers hitting bids (%.1fx)" % r60 if r60 is not None and r60 <= 0.67 else "",
                                         "hidden seller at %s" % u(cap[0]) if cap_block else ""] if x) or \
            ("buyers %.1fx sellers" % r60 if r60 is not None else "ok")
        check = (None, "tape too thin (%s)" % basis) if thin else (None, "no fresh prints") if not fresh else (not against, why_txt)
        prints = [[round(now - x[0]), x[1], x[2], x[3]] for x in tp[-25:]][::-1]
        lvl = lambda p, s: [[p, s, 0, ["IEX"]]] if p else []
        return dict(ok=True, flow=True, sym=sym, src="Order flow, %s tape (free)" % self.feed.upper(), age=round(age, 1), status=st,
                    fresh=fresh, bid=bid, ask=ask, last=last, spread=spread and round(spread, 4),
                    spread_pct=spread_pct and round(spread_pct, 2),
                    bids=lvl(bid, q.get("bs") or 0) if qfresh else [], asks=lvl(ask, q.get("as_") or 0) if qfresh else [],
                    bid_near=b180, ask_near=s180, bid_tot=b180, ask_tot=s180, imb=r180 and round(r180, 2), wall_min=10 ** 12,
                    tone=tone, headline=headline + (": " + ", ".join(reasons).lower() if reasons else "") + " [%s]" % basis,
                    reads=R, possible=P, check=check, to_entry=None, prints=prints, speed=speed and round(speed, 1),
                    r60=r60 and round(r60, 2), n180=n180, big_min=big_min,
                    entry=entry, stop=stop, max_price=mx, t1=t1)
