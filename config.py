"""
Settings for Momentum Desk.

Everything is read from environment variables, or from a file named `.env` next to this file
(one KEY=value per line). Copy `.env.example` to `.env` and fill it in. Never share `.env`.
"""
import os, sys
from datetime import time as dtime
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))


def _load_dotenv(path):
    """Minimal .env reader (no extra packages needed). Real environment variables win over the file."""
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8-sig") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k, v = k.strip(), v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                v = v[1:-1]
            os.environ.setdefault(k, v)


_load_dotenv(os.path.join(HERE, ".env"))


def env(name, default=""):
    return os.getenv(name, default).strip()


def env_bool(name, default=False):
    v = env(name, "1" if default else "0").lower()
    return v in ("1", "true", "yes", "on")


def env_float(name, default):
    try:
        return float(env(name, str(default)))
    except ValueError:
        return default


def env_time(name, default):
    try:
        h, m = env(name, default).split(":")
        return dtime(int(h), int(m))
    except ValueError:
        h, m = default.split(":")
        return dtime(int(h), int(m))


NY = ZoneInfo("America/New_York")

# ---- data (Alpaca) -------------------------------------------------------
KEY = env("APCA_API_KEY_ID")
SEC = env("APCA_API_SECRET_KEY")
FEED = env("ALPACA_FEED", "iex").lower()          # iex = free (partial market), sip = paid (full market)
WATCH = [s.strip().upper() for s in env("WATCHLIST").split(",") if s.strip()]
# Candles + volume from Yahoo (full market, free). Alpaca IEX stays on as the automatic backup. 0 = IEX only.
YAHOO_CANDLES = env_bool("YAHOO_CANDLES", True)

# ---- real-time Level 2 (Charles Schwab Trader API; free with a Schwab brokerage account) -----
SCHWAB_APP_KEY = env("SCHWAB_APP_KEY")
SCHWAB_APP_SECRET = env("SCHWAB_APP_SECRET")
SCHWAB_CALLBACK = env("SCHWAB_CALLBACK_URL", "https://127.0.0.1")   # must match the app's callback exactly
L2_MAX_SYMBOLS = int(env_float("L2_MAX_SYMBOLS", 12))               # order books streamed at once (top of the list)
# FREE alternative when Schwab is not set up: the live tape from Alpaca's websocket (your existing key), read as order
# flow (buyers vs sellers, hidden sellers/buyers, tape speed, big prints). Free plan: 1 connection, 30 symbols.
ORDER_FLOW = env_bool("ORDER_FLOW", True)
FLOW_MAX_SYMBOLS = int(env_float("FLOW_MAX_SYMBOLS", 30))

# ---- trading window (New York time) --------------------------------------
TRADE_FROM = env_time("TRADE_FROM", "09:30")     # set 07:00 to include pre-market setups
TRADE_UNTIL = env_time("TRADE_UNTIL", "11:00")
BRIEF_AT = env_time("MORNING_BRIEF_AT", "09:00")  # morning summary notification

# ---- risk (used for share counts in alerts; the dashboard lets each viewer override) --
ACCOUNT_SIZE = env_float("ACCOUNT_SIZE", 0)        # 0 = don't show share counts in alerts
RISK_PCT = env_float("RISK_PCT", 1.0)              # % of the account you accept to lose per trade
MAX_LOSSES = int(env_float("MAX_LOSSES_PER_DAY", 3))  # after this many losing trades in a day: no more BUY signals
MAX_TRADES_PER_STOCK = int(env_float("MAX_TRADES_PER_STOCK", 2))  # and never re-enter a stock that already lost today
LOSS_MIN_R = env_float("LOSS_MIN_R", 0.25)  # a trade counts as a LOSS (daily limit) only at -0.25R or worse; smaller = scratch

# ---- notifications --------------------------------------------------------
TELEGRAM_TOKEN = env("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT = env("TELEGRAM_CHAT_ID")
NTFY_TOPIC = env("NTFY_TOPIC")
NTFY_SERVER = env("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
NTFY_TOKEN = env("NTFY_TOKEN")
DISCORD_WEBHOOK = env("DISCORD_WEBHOOK_URL")
ALERT_LEVEL = env("ALERT_LEVEL", "ready").lower()  # ready = GET READY + BUY, buy = only BUY signals
ALERT_MIN_SCORE = int(env_float("ALERT_MIN_SCORE", 60))
# Hard gates: a stock failing any of these pillars is NO TRADE (never GET READY or BUY). Empty = old weighted behavior.
# Keys: price, float, rvol, volume, catalyst. An unknown float (data blocked) doesn't block.
# The catalyst is NOT a gate by default: a volatile stock trending up on a clean pullback is tradable without perfect news
# (news still adds points, dilution still blocks). Add ",catalyst" to demand a strong headline (FDA, contract, merger...).
# rvol is no longer a gate by default: the "Volume 3x+ normal" check already demands a crowd (5x was a second, stricter copy).
MUST_PILLARS = [x.strip() for x in env("MUST_PILLARS", "price,float").lower().split(",") if x.strip()]
# Weighted checks (key = 2 points, minor = 1): a BUY is allowed with up to this many points missing. Was 2: far too strict.
SOFT_ALLOWED = int(env_float("SOFT_ALLOWED", 5))
# Backtest stats (python replay.py --days 40 --save-stats): each alert shows its setup's track record, and a setup
# whose backtest lost money over at least STATS_MIN_TRADES trades is muted (NO TRADE). MUTE_LOSING_SETUPS=0 = show only.
MUTE_LOSING_SETUPS = env_bool("MUTE_LOSING_SETUPS", True)
STATS_MIN_TRADES = int(env_float("STATS_MIN_TRADES", 12))
# Mute only a CLEAR loser: average R per trade at or below this. A breakeven record (e.g. -0.02R) is noise, not a loser.
MUTE_BELOW_R = env_float("MUTE_BELOW_R", -0.10)
# ---- decisiveness: one committed answer per stock instead of a signal that flips every scan
# Conviction 0-100 (pillars + checklist margin + backtest edge + live record + tape + room + AI + time/market).
# A qualifying BUY at or above FULL_SIZE_MIN is a full-size BUY NOW; below it, BUY HALF (same plan, half the shares).
FULL_SIZE_MIN = int(env_float("FULL_SIZE_MIN", 70))
# Below this conviction there is no GET READY or BUY at all (WAIT instead); WEAK_MARKET_EXTRA is added on red days.
# OFF (0) by default: a 2026-12-10 backtest (21 days) showed a floor of 55 cut more winners than losers
# (+5.9R / 88 trades without it, -0.2R / 43 trades with it). Starting at 10:00 instead of 09:30 was worse still (-5.1R).
MIN_CONVICTION = int(env_float("MIN_CONVICTION", 0))
# Once a GET READY is called, its trigger and stop are FROZEN for this long (or until it triggers / breaks the stop).
# Before: a new pullback every few seconds moved the entry (VEEA 8.77 -> 8.90 -> 9.47 -> 9.51 in 4 minutes).
PLAN_LOCK_SEC = int(env_float("PLAN_LOCK_SEC", 600))
# A GET READY only drops back to WAIT when the reason holds this many scans in a row (one bad tick is not a reason).
DEMOTE_SCANS = int(env_float("DEMOTE_SCANS", 3))
# Execution (execution.py): the spread is judged against YOUR STOP DISTANCE, not the price. Over these fractions of the
# risk = NO TRADE (the fill alone eats the trade). Estimated spreads (no usable quote) get a little more room.
SPREAD_MAX_R = env_float("SPREAD_MAX_R", 0.35)          # real Level 2 spread
SPREAD_MAX_R_EST = env_float("SPREAD_MAX_R_EST", 0.40)  # spread estimated from the trades (both 10- and 20-candle estimates)
# An ESTIMATED spread (no Level 2) is a guess from candle wiggle: on a fast opener it reads volatility as spread
# (USNA 12-08: "~1.1%" = 21c on a $19 stock trading 750k shares) and vetoed every entry. Off = it only costs points
# and forces half size; a REAL Level 2 spread still blocks. 1 = old behavior (estimate can block).
SPREAD_EST_BLOCKS = env_bool("SPREAD_EST_BLOCKS", False)
# Price pillar gate. $2-20 is the sweet spot (still scored that way), but a $19 runner ticking $20.01 must not flip
# to NO TRADE mid-move. The hard gate only fails outside PRICE_MIN..PRICE_MAX.
PRICE_MIN = env_float("PRICE_MIN", 2)
PRICE_MAX = env_float("PRICE_MAX", 25)
# AI second opinion (Google Gemini, free key at aistudio.google.com). Empty key = off.
# The AI reads each stock in play like a trader (candles, news, rules) and says TAKE / WATCH / SKIP + the key level.
GEMINI_KEY = env("GEMINI_API_KEY")
GEMINI_MODEL = env("GEMINI_MODEL", "gemini-2.5-flash")
AI_WATCH_ALERTS = env_bool("AI_WATCH_ALERTS", True)      # phone alert "WATCH <stock>" when the AI rates a stock in play as a target
AI_WATCH_MIN = int(env_float("AI_WATCH_MIN", 70))         # minimum AI confidence for that alert
AI_WATCH_BOT_MIN = int(env_float("AI_WATCH_BOT_MIN", 60))  # ...AND the bot's own conviction must be at least this
WEAK_MARKET_EXTRA = int(env_float("WEAK_MARKET_EXTRA", 15)) # SPY/QQQ/IWM falling: every alert needs this much more conviction
AI_MAX_WATCH = int(env_float("AI_MAX_WATCH", 5))         # at most this many WATCH alerts a day (one per stock)
AI_MIN_CHG = env_float("AI_MIN_CHG", 10)                  # only stocks up this much % today are sent to the AI
AI_REFRESH_SEC = int(env_float("AI_REFRESH_SEC", 180))    # a fresh opinion per stock at most every 3 minutes
AI_MAX_CALLS = int(env_float("AI_MAX_CALLS", 200))        # daily cap on AI calls (cost / free-tier guard)
AI_TIMEOUT = int(env_float("AI_TIMEOUT", 30))
ALERT_MARKET_EVENTS = env_bool("ALERT_MARKET_EVENTS", True)
PUBLIC_URL = env("PUBLIC_URL").rstrip("/")         # e.g. https://desk.example.com, added as a link in alerts

# ---- server ---------------------------------------------------------------
DEMO = "--demo" in sys.argv or env_bool("DEMO")
HOST = env("HOST", "127.0.0.1")                   # 0.0.0.0 to accept connections from other machines
PORT = int(env_float("PORT", 8765))
DASHBOARD_PASSWORD = env("DASHBOARD_PASSWORD")
HEADLESS = "--no-browser" in sys.argv or env_bool("HEADLESS") or HOST not in ("127.0.0.1", "localhost")
INTERVAL = 2 if DEMO else max(1, int(env_float("SCAN_INTERVAL", 2)))   # seconds between scans (results are pushed to the dashboard live)
DATA_DIR = env("DATA_DIR") or HERE
LOG_LEVEL = env("LOG_LEVEL", "INFO").upper()
# Exit by itself at this New York time (for scheduled runs such as GitHub Actions). Empty = run forever.
_ru = env("RUN_UNTIL")
for _a in sys.argv:
    if _a.startswith("--until="):
        _ru = _a.split("=", 1)[1]
RUN_UNTIL = env_time("_UNUSED", _ru) if _ru else None

os.makedirs(DATA_DIR, exist_ok=True)
LOG_FILE = os.path.join(DATA_DIR, "signals_log.csv")
ALERT_STATE_FILE = os.path.join(DATA_DIR, "alert_state.json")
TRADES_FILE = os.path.join(DATA_DIR, "trades_state.json")
TRADE_LOG = os.path.join(DATA_DIR, "trades_log.csv")
STATS_FILE = os.path.join(DATA_DIR, "setup_stats.json")      # written by replay.py --save-stats
SCHWAB_TOKEN_FILE = os.path.join(DATA_DIR, "schwab_tokens.json")   # your Schwab login: keep it private like .env
WEB_FILE = os.path.join(HERE, "web", "index.html")
