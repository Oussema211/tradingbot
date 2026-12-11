# region imports
from AlgorithmImports import *
# endregion
"""
Small-Cap Momentum Engine (v2) - QuantConnect / LEAN, Python.

Paste into a QuantConnect project as main.py and run a backtest.

Two long-only setups, traded only on that day's "stocks in play"
(gappers with heavy opening volume):

  A) ORB: break of the 5-minute opening range, confirmed on a 1-minute close.
  B) VWAP RECLAIM: a stock that already ran pulls back to VWAP, then a strong
     green candle on rising volume closes back above it (your original setup,
     cleaned up).

What changed from v1, and why:
  * In-play selection at 9:36. A midnight universe can't know today's gap, so
    v1 traded whichever 20 names had the most dollar volume yesterday. v2 keeps
    a wide pool of small caps and ranks them at 9:36 by gap and opening
    relative volume (RVOL).
  * Correct previous close. v1 used iloc[-2], the close from TWO days back,
    and never refreshed it, so every gap after day 1 was wrong. v2 rolls the
    previous close and average daily volume (ADV) forward from its own bars
    every morning and skips symbols on split days (RAW prices).
  * No oversold positions. In v1, after the partial exit, the 2R limit order
    still held the full quantity, so it could sell more shares than were held.
    v2 keeps the stop and the target in step with the shares actually held
    after every fill.
  * Realistic costs. v1 set fees to $0. v2 keeps IB's fee model and adds
    volume-share slippage.
  * Exits: partial at +1R, stop to breakeven, trail the runner under the last
    N one-minute lows, a time stop for trades that go nowhere, exit on a close
    below VWAP before the partial, and a forced flat at FORCE_EXIT.
  * Risk: per-trade risk is halved after a losing streak, plus daily loss,
    daily trade and daily loser caps and a max-drawdown halt. A per-setup
    stats table prints at the end of the backtest.
  * Every key number can be changed from the QC Parameters panel, so you can
    run the optimizer on it.

No strategy is guaranteed to be profitable. Backtest it, then walk it forward
on a year you did NOT tune on (e.g. tune on 2024, check 2025) before trusting
it with money.
"""

from datetime import time, timedelta, datetime


class SmallCapMomentumEngine(QCAlgorithm):

    # ------------------------------------------------------------------ setup
    def initialize(self):
        self.set_start_date(2025, 1, 1)
        self.set_end_date(2025, 12, 31)
        self.set_time_zone(TimeZones.NEW_YORK)
        self.set_cash(self._p("cash", 1000.0))

        # Cash account at IB: no shorting, no margin, T+1 settlement modeled.
        self.set_brokerage_model(BrokerageName.INTERACTIVE_BROKERS_BROKERAGE, AccountType.CASH)
        # Keep IB's real fee model (v1 zeroed it), add volume-based slippage.
        self.set_security_initializer(
            MomentumSecurityInitializer(self.brokerage_model, SecuritySeeder.NULL))

        # ---------------- risk ----------------
        self.RISK_PER_TRADE = self._p("risk_per_trade", 0.02)        # 2% of equity at risk per trade
        self.LOSING_STREAK_CUT = self._p("losing_streak_cut", 3)      # after N losers in a row ...
        self.LOSING_STREAK_SCALE = self._p("losing_streak_scale", 0.5)  # ... risk this fraction until a winner
        self.MAX_DAILY_LOSS_PCT = self._p("max_daily_loss_pct", 0.04)
        self.MAX_DAILY_TRADES = self._p("max_daily_trades", 3)
        self.MAX_DAILY_LOSERS = self._p("max_daily_losers", 2)
        self.MAX_CONCURRENT = self._p("max_concurrent", 1)
        self.MAX_DRAWDOWN_HALT = self._p("max_drawdown_halt", 0.35)   # stop trading at -35% from peak
        self.CASH_BUFFER = 0.95                                        # never use the last 5% of cash
        self.MAX_PCT_OF_BAR_VOL = 0.10                                 # size <= 10% of the entry bar's volume

        # ---------------- stops / exits ----------------
        self.MIN_STOP_PCT = self._p("min_stop_pct", 0.015)   # stop at least 1.5% away (noise)
        self.MAX_STOP_PCT = self._p("max_stop_pct", 0.06)    # never risk more than 6% per share
        self.PARTIAL_R = self._p("partial_r", 1.0)           # sell half at +1R
        self.PARTIAL_FRACTION = self._p("partial_fraction", 0.5)
        self.BE_OFFSET_PCT = 0.002                           # breakeven stop sits +0.2% (covers fees)
        self.TRAIL_BARS = self._p("trail_bars", 5)           # runner trails under the last 5 one-minute lows
        self.TIME_STOP_MIN = self._p("time_stop_min", 20)    # no +0.5R within 20 min -> out
        self.EXIT_BELOW_VWAP = self._p("exit_below_vwap", 1) == 1

        # ---------------- universe pool (overnight) ----------------
        self.MIN_PRICE = self._p("min_price", 2.0)
        self.MAX_PRICE = self._p("max_price", 20.0)
        self.MAX_SHARES_OUT = self._p("max_shares_out", 30_000_000)   # QC has no float; shares outstanding is the proxy
        self.MIN_PREV_DOLLAR_VOL = self._p("min_prev_dollar_vol", 500_000)
        self.UNIVERSE_SIZE = self._p("universe_size", 300)
        self.ADV_DAYS = 20

        # ---------------- in-play filter (9:36) ----------------
        self.OR_MINUTES = self._p("or_minutes", 5)
        self.MIN_GAP_PCT = self._p("min_gap_pct", 8.0)
        self.MAX_GAP_PCT = self._p("max_gap_pct", 300.0)              # bigger = probably a data error
        self.MIN_OPEN_RVOL = self._p("min_open_rvol", 8.0)            # opening-range vol vs average 5-min vol
        self.MIN_OR_DOLLAR_VOL = self._p("min_or_dollar_vol", 250_000)
        self.MAX_OR_RANGE_PCT = self._p("max_or_range_pct", 0.15)     # skip wild opens (range > 15%)
        self.MAX_IN_PLAY = self._p("max_in_play", 5)

        # ---------------- setups ----------------
        self.USE_ORB = self._p("use_orb", 1) == 1
        self.USE_VWAP = self._p("use_vwap", 1) == 1
        self.MAX_CHASE_PCT = self._p("max_chase_pct", 0.03)           # don't buy >3% above the OR high
        self.ORB_VOL_MULT = self._p("orb_vol_mult", 1.2)
        self.VWAP_VOL_MULT = self._p("vwap_vol_mult", 1.5)
        self.VWAP_MIN_EXTENSION = self._p("vwap_min_extension", 0.03)  # must have run 3%+ above VWAP first

        # ---------------- clock ----------------
        self.OR_END = time(9, 30 + self.OR_MINUTES)
        self.ORB_LAST_ENTRY = time(10, 30)
        self.VWAP_FIRST_ENTRY = time(9, 45)
        self.TRADE_END = time(11, 0)
        self.FORCE_EXIT = time(12, 0)

        # ---------------- data ----------------
        self.universe_settings.resolution = Resolution.MINUTE
        self.universe_settings.extended_market_hours = False
        self.universe_settings.data_normalization_mode = DataNormalizationMode.RAW
        self.add_universe(self.select_universe)

        self.spy = self.add_equity("SPY", Resolution.MINUTE).symbol
        self.set_benchmark(self.spy)

        # ---------------- state ----------------
        self.sd = {}                       # Symbol -> SymbolState
        self.in_play = set()
        self.peak_equity = self.portfolio.total_portfolio_value
        self.halted = False
        self.daily_start_equity = self.portfolio.total_portfolio_value
        self.daily_trades = 0
        self.daily_losers = 0
        self.consecutive_losses = 0
        self.trade_log = []                # (setup, pnl, r)

        self.schedule.on(self.date_rules.every_day(self.spy), self.time_rules.at(9, 25), self.start_of_day)
        self.schedule.on(self.date_rules.every_day(self.spy),
                         self.time_rules.after_market_open(self.spy, self.OR_MINUTES + 1),
                         self.select_in_play)
        self.schedule.on(self.date_rules.every_day(self.spy),
                         self.time_rules.at(self.FORCE_EXIT.hour, self.FORCE_EXIT.minute),
                         self.force_exit_all)

    def _p(self, name, default):
        """Read a QC parameter if set, else use the default (keeps its type)."""
        raw = self.get_parameter(name)
        if raw is None or str(raw).strip() == "":
            return default
        try:
            return type(default)(float(raw)) if isinstance(default, int) else type(default)(raw)
        except Exception:
            return default

    # --------------------------------------------------------------- universe
    def select_universe(self, fundamental):
        if self.halted:
            return []
        pool = []
        for f in fundamental:
            if not f.has_fundamental_data:
                continue
            # Wider price band than the trade filter: a $1.60 stock can gap to $2.20.
            if not (self.MIN_PRICE * 0.7 <= f.price <= self.MAX_PRICE * 1.2):
                continue
            if f.dollar_volume < self.MIN_PREV_DOLLAR_VOL:
                continue
            so = f.company_profile.shares_outstanding
            if not so or so != so or so <= 0 or so > self.MAX_SHARES_OUT:
                continue
            pool.append(f)
        pool.sort(key=lambda f: f.dollar_volume, reverse=True)
        return [f.symbol for f in pool[:self.UNIVERSE_SIZE]]

    def on_securities_changed(self, changes):
        added = [s.symbol for s in changes.added_securities
                 if s.symbol != self.spy and s.symbol not in self.sd]
        if added:
            hist = self.history(added, self.ADV_DAYS + 1, Resolution.DAILY)
            for sym in added:
                y_close, vols = 0.0, []
                try:
                    df = hist.loc[sym]
                    y_close = float(df["close"].iloc[-1])
                    vols = [float(v) for v in df["volume"].iloc[-self.ADV_DAYS:]]
                except Exception:
                    pass
                self.sd[sym] = SymbolState(sym, y_close, vols, self.ADV_DAYS)

        for s in changes.removed_securities:
            st = self.sd.get(s.symbol)
            if st and not self.portfolio[s.symbol].invested and not st.pending_entry:
                del self.sd[s.symbol]
                self.in_play.discard(s.symbol)

    # --------------------------------------------------------- daily routine
    def start_of_day(self):
        for st in self.sd.values():
            st.roll_day()
        self.in_play = set()
        self.daily_start_equity = self.portfolio.total_portfolio_value
        self.daily_trades = 0
        self.daily_losers = 0

    def select_in_play(self):
        ranked = []
        for sym, st in self.sd.items():
            if st.skip_today or st.y_close <= 0 or st.day_open <= 0 or st.or_volume <= 0:
                continue
            gap = (st.day_open / st.y_close - 1.0) * 100.0
            if gap < self.MIN_GAP_PCT or gap > self.MAX_GAP_PCT:
                continue
            if not (self.MIN_PRICE <= st.last_close <= self.MAX_PRICE):
                continue
            if st.or_close <= st.day_open:            # opening range must be green
                continue
            if st.or_dollar_volume < self.MIN_OR_DOLLAR_VOL:
                continue
            if st.or_high <= 0 or (st.or_high - st.or_low) / st.or_high > self.MAX_OR_RANGE_PCT:
                continue
            adv = st.avg_daily_volume()
            if adv <= 0:
                continue
            open_rvol = st.or_volume / (adv * self.OR_MINUTES / 390.0)
            if open_rvol < self.MIN_OPEN_RVOL:
                continue
            st.gap_pct, st.open_rvol = gap, open_rvol
            ranked.append((open_rvol, sym))

        ranked.sort(key=lambda x: x[0], reverse=True)
        self.in_play = set(sym for _, sym in ranked[:self.MAX_IN_PLAY])
        if self.in_play:
            self.log("IN PLAY " + ", ".join(
                f"{s.value}(gap {self.sd[s].gap_pct:.0f}% rvol {self.sd[s].open_rvol:.0f}x)"
                for _, s in ranked[:self.MAX_IN_PLAY]))

    def force_exit_all(self):
        self.in_play = set()
        for sym, st in self.sd.items():
            if self.portfolio[sym].invested:
                self.liquidate(sym, tag="FORCE EXIT")

    # ------------------------------------------------------------------ data
    def on_data(self, data: Slice):
        # Splits (RAW prices): don't trust today's gap or volume numbers.
        for sym, split in data.splits.items():
            st = self.sd.get(sym)
            if st and split.type == SplitType.SPLIT_OCCURRED:
                st.apply_split(float(split.split_factor))

        equity = self.portfolio.total_portfolio_value
        self.peak_equity = max(self.peak_equity, equity)
        if not self.halted and equity <= self.peak_equity * (1.0 - self.MAX_DRAWDOWN_HALT):
            self.log(f"DRAWDOWN HALT: equity ${equity:.2f}, peak ${self.peak_equity:.2f}")
            self.halted = True
            self.liquidate()
        if self.halted:
            return

        now = self.time.time()
        for sym, bar in data.bars.items():
            st = self.sd.get(sym)
            if st is None:
                continue
            avg_vol = st.avg_bar_volume()          # average of PRIOR bars, before this one is added
            st.update_bar(bar, self.OR_END)

            if self.portfolio[sym].invested:
                self.manage_position(sym, st, bar)
                continue

            if sym not in self.in_play or st.pending_entry or st.skip_today:
                continue
            if now > self.TRADE_END or not self.can_enter(equity):
                continue

            signal = None
            if self.USE_ORB and not st.orb_taken and now <= self.ORB_LAST_ENTRY:
                signal = self.check_orb(st, bar, avg_vol)
            if signal is None and self.USE_VWAP and not st.vwap_taken and now >= self.VWAP_FIRST_ENTRY:
                signal = self.check_vwap_reclaim(st, bar, avg_vol)
            if signal is not None:
                setup, stop = signal
                self.enter(sym, st, bar, setup, stop)

    # ---------------------------------------------------------------- setups
    def check_orb(self, st, bar, avg_vol):
        if st.or_high <= 0:
            return None
        if not (st.or_high < bar.close <= st.or_high * (1.0 + self.MAX_CHASE_PCT)):
            return None
        if bar.close <= bar.open or bar.close <= st.vwap():
            return None
        if avg_vol > 0 and bar.volume < avg_vol * self.ORB_VOL_MULT:
            return None
        return "ORB", st.or_low - 0.01

    def check_vwap_reclaim(self, st, bar, avg_vol):
        vwap = st.vwap()
        if vwap <= 0 or st.bars.count < 3:
            return None
        if st.day_high < vwap * (1.0 + self.VWAP_MIN_EXTENSION):    # it must have run first
            return None
        if not (vwap * 0.985 <= bar.low <= vwap * 1.01):           # pulled back into VWAP
            return None
        if bar.close <= vwap or bar.close <= bar.open:             # reclaimed with a green candle
            return None
        rng = bar.high - bar.low
        if rng <= 0 or (bar.close - bar.low) / rng < 0.60:         # closed in the top 40% of the bar
            return None
        if avg_vol <= 0 or bar.volume < avg_vol * self.VWAP_VOL_MULT:
            return None
        pullback_low = min(bar.low, st.bars[1].low)
        return "VWAP", min(pullback_low * 0.995, vwap * 0.99)

    # ----------------------------------------------------------------- entry
    def can_enter(self, equity):
        if self.daily_trades >= self.MAX_DAILY_TRADES or self.daily_losers >= self.MAX_DAILY_LOSERS:
            return False
        if equity <= self.daily_start_equity * (1.0 - self.MAX_DAILY_LOSS_PCT):
            return False
        open_positions = sum(1 for s, st in self.sd.items()
                             if self.portfolio[s].invested or st.pending_entry)
        return open_positions < self.MAX_CONCURRENT

    def enter(self, sym, st, bar, setup, raw_stop):
        entry = bar.close
        stop = max(raw_stop, entry * (1.0 - self.MAX_STOP_PCT))   # cap the risk per share
        stop = min(stop, entry * (1.0 - self.MIN_STOP_PCT))       # but keep it outside the noise
        rps = entry - stop
        if rps <= 0:
            return

        equity = self.portfolio.total_portfolio_value
        risk = equity * self.RISK_PER_TRADE
        if self.consecutive_losses >= self.LOSING_STREAK_CUT:
            risk *= self.LOSING_STREAK_SCALE

        qty = int(risk / rps)
        qty = min(qty, int(self.portfolio.cash * self.CASH_BUFFER / entry))  # settled cash only
        qty = min(qty, int(bar.volume * self.MAX_PCT_OF_BAR_VOL))
        if qty < 1:
            return

        if setup == "ORB":
            st.orb_taken = True
        else:
            st.vwap_taken = True
        st.setup = setup
        st.planned_stop = stop
        st.equity_before = equity
        st.pending_entry = True          # set BEFORE the order: backtest fills fire on_order_event inline
        self.daily_trades += 1
        self.market_order(sym, qty, tag=f"{setup} entry, stop {stop:.2f}")

    # ------------------------------------------------------------ management
    def manage_position(self, sym, st, bar):
        if st.entry_price <= 0 or st.risk_per_share <= 0:
            return
        st.max_high = max(st.max_high, bar.high)
        minutes_in = (self.time - st.entry_time).total_seconds() / 60.0 if st.entry_time else 0

        if not st.took_partial:
            # Time stop: momentum should work quickly.
            if minutes_in >= self.TIME_STOP_MIN and st.max_high < st.entry_price + 0.5 * st.risk_per_share:
                self.liquidate(sym, tag="TIME STOP")
                return
            # Lost VWAP on a closing basis before paying: get out.
            if self.EXIT_BELOW_VWAP and minutes_in >= 2 and bar.close < st.vwap():
                self.liquidate(sym, tag="LOST VWAP")
                return
        else:
            n = min(self.TRAIL_BARS, st.bars.count)
            if n >= 2:
                trail = round(min(st.bars[i].low for i in range(n)) - 0.01, 2)
                if trail > st.stop_price:
                    st.stop_price = trail
                    self.sync_stop(sym, st)

    def sync_stop(self, sym, st):
        """Keep the protective stop sized to the shares actually held."""
        qty = self.portfolio[sym].quantity
        if qty <= 0:
            return
        if is_open(st.stop_ticket):
            fields = UpdateOrderFields()
            fields.quantity = -qty
            fields.stop_price = st.stop_price
            st.stop_ticket.update(fields)
        else:
            st.stop_ticket = self.stop_market_order(sym, -qty, st.stop_price, tag="STOP")

    # ---------------------------------------------------------------- orders
    def on_order_event(self, e: OrderEvent):
        st = self.sd.get(e.symbol)
        if st is None:
            return
        if e.status in (OrderStatus.CANCELED, OrderStatus.INVALID):
            if e.direction == OrderDirection.BUY and st.pending_entry:
                st.pending_entry = False
            return
        if e.status not in (OrderStatus.FILLED, OrderStatus.PARTIALLY_FILLED):
            return

        if e.direction == OrderDirection.BUY and (st.pending_entry or st.entry_price > 0):
            if e.status == OrderStatus.FILLED:
                st.pending_entry = False
            self.on_entry_fill(e.symbol, st)
        elif e.direction == OrderDirection.SELL:
            self.on_exit_fill(e.symbol, st, e)

    def on_entry_fill(self, sym, st):
        h = self.portfolio[sym]
        if h.quantity <= 0:
            return
        if st.entry_price <= 0:
            st.entry_price = float(h.average_price)
            st.risk_per_share = max(st.entry_price - st.planned_stop, st.entry_price * self.MIN_STOP_PCT)
            st.stop_price = round(st.entry_price - st.risk_per_share, 2)
            st.entry_time = self.time
            st.max_high = st.entry_price
        st.initial_risk = st.risk_per_share * h.quantity
        self.sync_stop(sym, st)

        part_qty = int(h.quantity * self.PARTIAL_FRACTION)
        if part_qty >= 1 and not st.took_partial:
            target = round(st.entry_price + st.risk_per_share * self.PARTIAL_R, 2)
            if is_open(st.target_ticket):
                fields = UpdateOrderFields()
                fields.quantity = -part_qty
                st.target_ticket.update(fields)
            else:
                st.target_ticket = self.limit_order(sym, -part_qty, target, tag=f"+{self.PARTIAL_R}R PARTIAL")

    def on_exit_fill(self, sym, st, e):
        qty = self.portfolio[sym].quantity

        if qty <= 0:                                   # flat: close the books on this trade
            if qty < 0:                                # should never happen; never stay short
                self.market_order(sym, -qty, tag="SAFETY FLATTEN")
            for t in (st.stop_ticket, st.target_ticket):
                if is_open(t):
                    t.cancel()
            self.record_trade(sym, st)
            st.reset_trade()
            return

        # Still holding part of the position.
        if st.target_ticket is not None and e.order_id == st.target_ticket.order_id \
                and e.status == OrderStatus.FILLED:
            st.took_partial = True
            st.stop_price = max(st.stop_price, round(st.entry_price * (1.0 + self.BE_OFFSET_PCT), 2))
        if is_open(st.target_ticket) and abs(st.target_ticket.quantity) > qty:
            fields = UpdateOrderFields()
            fields.quantity = -qty
            st.target_ticket.update(fields)
        self.sync_stop(sym, st)

    def record_trade(self, sym, st):
        if st.entry_price <= 0:
            return
        pnl = self.portfolio.total_portfolio_value - st.equity_before   # fees included
        r = pnl / st.initial_risk if st.initial_risk > 0 else 0.0
        self.trade_log.append((st.setup, pnl, r))
        if pnl < 0:
            self.consecutive_losses += 1
            self.daily_losers += 1
        else:
            self.consecutive_losses = 0
        self.log(f"CLOSED {sym.value} {st.setup}: P&L ${pnl:.2f} ({r:+.2f}R), "
                 f"equity ${self.portfolio.total_portfolio_value:.2f}")

    # ---------------------------------------------------------------- report
    def on_end_of_algorithm(self):
        if not self.trade_log:
            self.log("No trades. Loosen min_gap_pct / min_open_rvol or widen the universe.")
            return
        for setup in sorted(set(t[0] for t in self.trade_log)) + ["ALL"]:
            rows = [t for t in self.trade_log if setup == "ALL" or t[0] == setup]
            wins = [t for t in rows if t[1] > 0]
            gross_win = sum(t[1] for t in wins)
            gross_loss = -sum(t[1] for t in rows if t[1] <= 0)
            pf = gross_win / gross_loss if gross_loss > 0 else float("inf")
            self.log(f"[{setup}] trades {len(rows)}, win {100.0 * len(wins) / len(rows):.0f}%, "
                     f"avg {sum(t[2] for t in rows) / len(rows):+.2f}R, "
                     f"profit factor {pf:.2f}, net ${sum(t[1] for t in rows):.2f}")


# ====================================================================== helpers
def is_open(ticket):
    return ticket is not None and ticket.status in (
        OrderStatus.NEW, OrderStatus.SUBMITTED, OrderStatus.PARTIALLY_FILLED, OrderStatus.UPDATE_SUBMITTED)


class MomentumSecurityInitializer(BrokerageModelSecurityInitializer):
    """Keeps the brokerage's fee/fill/buying-power models; adds slippage."""

    def __init__(self, brokerage_model, security_seeder):
        super().__init__(brokerage_model, security_seeder)

    def initialize(self, security):
        super().initialize(security)
        security.set_slippage_model(VolumeShareSlippageModel())


class SymbolState:
    def __init__(self, symbol, y_close, daily_volumes, adv_days):
        self.symbol = symbol
        self.y_close = y_close
        self.last_close = y_close
        self.adv_days = adv_days
        self.adv = RollingWindow[float](adv_days)
        for v in daily_volumes:              # oldest first, so [0] ends up as the latest day
            self.adv.add(v)
        self.vol_window = RollingWindow[float](20)
        self.bars = RollingWindow[TradeBar](30)
        self.session_volume = 0.0
        self.gap_pct = 0.0
        self.open_rvol = 0.0
        self.reset_intraday()
        self.reset_trade()
        self.pending_entry = False

    # ---- daily
    def roll_day(self):
        if self.session_volume > 0:
            self.adv.add(self.session_volume)
        if self.last_close > 0:
            self.y_close = self.last_close
        self.session_volume = 0.0
        self.reset_intraday()

    def reset_intraday(self):
        self.day_open = 0.0
        self.day_high = 0.0
        self.or_high = 0.0
        self.or_low = 0.0
        self.or_close = 0.0
        self.or_volume = 0.0
        self.or_dollar_volume = 0.0
        self.cum_pv = 0.0
        self.cum_vol = 0.0
        self.orb_taken = False
        self.vwap_taken = False
        self.skip_today = False
        self.vol_window = RollingWindow[float](20)
        self.bars = RollingWindow[TradeBar](30)

    def apply_split(self, factor):
        """Rescale history to post-split shares and sit out the split day."""
        if factor > 0:
            vols = [v / factor for v in reversed(list(self.adv))]
            self.adv = RollingWindow[float](self.adv_days)
            for v in vols:
                self.adv.add(v)
            self.y_close *= factor
            self.last_close *= factor
        self.skip_today = True

    # ---- intraday
    def update_bar(self, bar, or_end):
        if self.day_open <= 0:
            self.day_open = float(bar.open)
        self.day_high = max(self.day_high, float(bar.high))
        self.session_volume += float(bar.volume)
        self.last_close = float(bar.close)

        typical = (bar.high + bar.low + bar.close) / 3.0
        self.cum_pv += float(typical * bar.volume)
        self.cum_vol += float(bar.volume)

        if bar.time.time() < or_end:          # bar.time = bar START
            self.or_high = max(self.or_high, float(bar.high))
            self.or_low = float(bar.low) if self.or_low <= 0 else min(self.or_low, float(bar.low))
            self.or_close = float(bar.close)
            self.or_volume += float(bar.volume)
            self.or_dollar_volume += float(bar.volume * bar.close)

        self.vol_window.add(float(bar.volume))
        self.bars.add(bar)

    def vwap(self):
        return self.cum_pv / self.cum_vol if self.cum_vol > 0 else 0.0

    def avg_bar_volume(self):
        n = self.vol_window.count
        return sum(self.vol_window[i] for i in range(n)) / n if n > 0 else 0.0

    def avg_daily_volume(self):
        n = self.adv.count
        return sum(self.adv[i] for i in range(n)) / n if n > 0 else 0.0

    # ---- trade
    def reset_trade(self):
        self.setup = ""
        self.planned_stop = 0.0
        self.entry_price = 0.0
        self.risk_per_share = 0.0
        self.stop_price = 0.0
        self.initial_risk = 0.0
        self.equity_before = 0.0
        self.entry_time = None
        self.max_high = 0.0
        self.took_partial = False
        self.stop_ticket = None
        self.target_ticket = None
