"""
EXECUTION CHECK: can you actually get in and out at the planned prices? (what an experienced trader checks before clicking)

A setup on the chart is worth nothing if the fill is bad. This module answers, for one stock and one plan:
  1. Is the quote REAL?  A free IEX quote is often empty (0), one-sided, locked (bid = ask, "spread zero"), crossed
     (bid > ask) or minutes old on a thin small cap. None of those is the market: they mean "unknown", never "free".
     On a real full-market quote (Schwab), locked / crossed means a fast market or a coming halt.
  2. What is the TRUE spread?  Best source wins:
        Schwab Level 2 (real)  >  IEX two-sided quote (an UPPER BOUND: the full-market spread can never be wider than
        any single exchange's valid quote)  >  estimated from the trades themselves (Abdi-Ranaldo estimator on 1-minute
        candles: how far closes sit from the middle of each candle's range, the bid-ask bounce).
  3. Spread vs RISK, not vs price.  A 5c spread on a $5 stock is 1%: "fine". But with a 15c stop it is a third of your
     risk lost the moment you buy, and you pay it again when you sell. Rule of thumb: spread up to 20% of the stop
     distance is fine, 35%+ kills the edge.
  4. Does your size fit the volume?  Your shares vs the shares traded per minute. Over ~10% of a minute's volume your own
     order moves the price (slippage); over 25% you are the market.
  5. LULD halts.  US stocks halt for 5 minutes when price moves outside a band around the last 5 minutes' average
     (10% for $3+, 20% for $0.75-3, doubled before 9:45 and after 15:35). Buying right under the upper band often means
     getting halted the moment you're in, and a target above the band can only be reached after a halt.
Pure functions, no network: easy to test, used by the scanner for every stock on every scan.
"""
import math

import config as C
from datetime import datetime, time as dtime


def classify_quote(q, price, now_ts=None, quote_ts=None, real=False):
    """dict(state, bid, ask, spread_pct, why). state: ok / none / one_sided / locked / crossed / stale."""
    bid, ask = (q or {}).get("bp") or 0, (q or {}).get("ap") or 0
    src = "Level 2 (real)" if real else "IEX only"
    if not bid and not ask:
        return dict(state="none", why="no quote on %s" % src)
    if not bid or not ask:
        return dict(state="one_sided", why="only a %s on %s" % ("bid" if bid else "ask", src))
    if price and (abs(bid / price - 1) > 0.25 or abs(ask / price - 1) > 0.25):
        return dict(state="stale", bid=bid, ask=ask, why="quote %s/%s far from the last trade $%.2f (%s)" % (bid, ask, price, src))
    if ask == bid:
        return dict(state="locked", bid=bid, ask=ask, why="bid = ask $%.2f (locked, spread zero is NOT real)" % bid)
    if ask < bid:
        return dict(state="crossed", bid=bid, ask=ask, why="bid $%.2f above ask $%.2f (crossed)" % (bid, ask))
    if quote_ts and now_ts and now_ts - quote_ts > 60:
        return dict(state="stale", bid=bid, ask=ask, why="quote is %d s old (%s)" % (now_ts - quote_ts, src))
    mid = (bid + ask) / 2
    return dict(state="ok", bid=bid, ask=ask, spread=ask - bid, spread_pct=(ask - bid) / mid * 100, why=src)


def spread_from_trades(bars, n=20):
    """Abdi & Ranaldo (2017) spread estimate from candles, in % of price. None if not enough clean candles.
    s^2 = 4 * mean[(c_t - m_t) * (c_t - m_t+1)], with log close c and log mid-range m = (log h + log l) / 2."""
    b = [x for x in bars[-(n + 1):] if x.get("h") and x.get("l") and x.get("c") and x["h"] >= x["l"] > 0]
    if len(b) < 8:
        return None
    vals = []
    for i in range(len(b) - 1):
        c = math.log(b[i]["c"])
        m0 = (math.log(b[i]["h"]) + math.log(b[i]["l"])) / 2
        m1 = (math.log(b[i + 1]["h"]) + math.log(b[i + 1]["l"])) / 2
        vals.append((c - m0) * (c - m1))
    s2 = 4 * sum(vals) / len(vals)
    if s2 <= 0:
        return None            # a strong trend swamps the bid-ask bounce: no estimate, NEVER "zero spread"
    tick = 0.01 / b[-1]["c"] * 100     # a spread is never under one cent
    return round(max(math.sqrt(s2) * 100, tick), 2)


def luld(bars, price, now):
    """Limit Up / Limit Down band from the last 5 one-minute closes. dict(up, down, pct, dist_up_pct) or None."""
    cl = [x["c"] for x in bars[-5:] if x.get("c")]
    if len(cl) < 3 or not price:
        return None
    ref = sum(cl) / len(cl)
    pct = 0.10 if ref >= 3 else 0.20 if ref >= 0.75 else min(0.75, 0.15 / ref)
    t = now.time()
    if t < dtime(9, 45) or t >= dtime(15, 35):
        pct *= 2
    up, down = ref * (1 + pct), ref * (1 - pct)
    return dict(ref=round(ref, 2), up=round(up, 2), down=round(down, 2), pct=round(pct * 100),
                dist_up_pct=round((up / price - 1) * 100, 1))


def assess(q, price, bars, now, entry=None, stop=None, max_price=None, target=None, real=False, quote_ts=None,
           account=0, risk_pct=1.0):
    """Everything above for one stock. Returns a dict the scanner turns into checks, tips and the conviction part."""
    now_ts = now.timestamp()
    qq = classify_quote(q, price, now_ts, quote_ts, real)
    est = spread_from_trades(bars)
    est10 = spread_from_trades(bars, 10)
    r = (entry - stop) if entry and stop and entry > stop else None
    # the best spread we can trust, and how much we trust it. A valid IEX quote is only a CEILING on the real spread
    # (the full market is never wider than one exchange's valid quote): a tight ceiling proves the spread is tight,
    # a wide one proves nothing (12-07: IEX showed $0.95-$2.49 spreads on $5-8 stocks it barely trades).
    bound = qq["spread_pct"] if qq["state"] == "ok" and not real else None
    bound_tight = bool(bound is not None and r and price and bound / 100 * price / r <= 0.20)
    if real and qq["state"] == "ok":
        sp, how = qq["spread_pct"], "real"
    elif bound_tight:
        sp, how = (min(bound, est) if est is not None else bound), "iex"
    elif est is not None:
        sp, how = (min(bound, est) if bound is not None else est), "est"
    else:
        sp, how = None, "unknown"
    sp_usd = sp / 100 * price if sp is not None and price else None
    sp_r = round(sp_usd / r, 2) if sp_usd is not None and r else None
    # size vs volume (needs an account size to know your shares)
    shares = None
    if account and r:
        shares = int(min(account * risk_pct / 100 / r, account / (max_price or entry)))
    vols = [x.get("v") or 0 for x in bars[-6:-1]]
    per_min = sum(vols) / len(vols) if vols else None
    part_pct = round(100 * shares / per_min, 1) if shares and per_min else None
    band = luld(bars, price, now)
    fast = real and qq["state"] in ("locked", "crossed")      # a REAL locked/crossed market: halt or chaos
    # verdicts
    if sp_r is None:
        sp_ok = None
    else:
        sp_ok = sp_r <= 0.20
    hard = None
    if how == "real" and sp_r is not None and sp_r > C.SPREAD_MAX_R:
        hard = "real spread %.0f%% of your risk (%.2f%%): the fill alone eats the trade" % (sp_r * 100, sp)
    elif C.SPREAD_EST_BLOCKS and how == "est" and sp_r is not None and sp_r > C.SPREAD_MAX_R_EST and est10 is not None and est10 / 100 * price / r > C.SPREAD_MAX_R_EST:
        # estimated (or IEX-bounded): a bit more margin for the estimate, but a stop inside the stock's normal
        # bid-ask bounce gets hit by noise (JLHL 12-07: 10c stop, ~4c bounce -> stopped in 3 minutes)
        hard = "stop too tight for this stock: its spread (~%.2f%%, %s) is %.0f%% of your risk" % (sp, src_short(how), sp_r * 100)
    elif fast:
        hard = "real quote %s: fast market / likely halt" % qq["state"]
    size_ok = None if part_pct is None else part_pct <= 10
    near_band = band is not None and band["dist_up_pct"] < 2
    tgt_over_band = bool(band and target and target > band["up"])
    # conviction points: execution quality, -8 .. +5
    if hard:
        pts = -8
    elif sp_ok and how == "real":
        pts = 5
    elif sp_ok:
        pts = 3
    elif sp_ok is False:
        pts = -5
    else:
        pts = -3                       # nobody knows the spread: an expert assumes it is not free
    if size_ok is False:
        pts -= 3
    if near_band:
        pts -= 2
    # how sure we are about the spread decides the size: unverified + not clearly tight = half size
    half = how in ("unknown", "est") and not (sp_ok and sp_r is not None and sp_r <= 0.10)
    src_txt = {"real": "real (Level 2)", "iex": "IEX quote (a ceiling: real is at most this)",
               "est": "estimated from trades (quote unusable)", "unknown": "unknown"}[how]
    return dict(quote=qq, spread_pct=None if sp is None else round(sp, 2), spread_usd=None if sp_usd is None else round(sp_usd, 3),
                spread_r=sp_r, spread_src=how, spread_txt=src_txt, est_pct=est, spread_ok=sp_ok, hard=hard,
                shares=shares, per_min=None if per_min is None else int(per_min), part_pct=part_pct, size_ok=size_ok,
                luld=band, near_band=near_band, tgt_over_band=tgt_over_band, pts=pts, half=half)


def src_short(how):
    return {"real": "real", "iex": "IEX ceiling", "est": "estimated from trades", "unknown": "?"}[how]


def line(ex):
    """One short line for alerts: 'Spread 0.8% = 12% of risk (real) · size 4% of 1-min vol · LULD +6.2%'."""
    if not ex:
        return None
    bits = []
    if ex["spread_pct"] is not None:
        bits.append("Spread %.2f%%%s (%s)" % (ex["spread_pct"], " = %d%% of risk" % round(ex["spread_r"] * 100) if ex["spread_r"] is not None else "",
                                              {"real": "real", "iex": "IEX ceiling", "est": "est.", "unknown": "?"}[ex["spread_src"]]))
    else:
        bits.append("Spread unknown (%s)" % ex["quote"]["why"])
    if ex["part_pct"] is not None:
        bits.append("size %.0f%% of 1-min vol" % ex["part_pct"])
    if ex["luld"]:
        bits.append("halt band +%.1f%%" % ex["luld"]["dist_up_pct"])
    return " · ".join(bits)
