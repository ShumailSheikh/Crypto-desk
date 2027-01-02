"""Configuration for the Solana Paper-Trading Desk (simulated money only)."""
import os
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

BASE_DIR = Path(__file__).resolve().parent.parent
STATE_DIR = Path(os.environ.get("PAPER_DESK_STATE_DIR", str(BASE_DIR / "state")))
DB_PATH = STATE_DIR / "desk.db"
SNAPSHOT_PATH = STATE_DIR / "dashboard_snapshot.json"
LOCK_PATH = STATE_DIR / "cycle.lock"
SEED_SQL_PATH = BASE_DIR / "seed" / "desk-state.sql"

CT_TZ = ZoneInfo("America/Chicago")

# Trial deadline. The Actions loop disables the workflow at this Central time.
TRIAL_DEADLINE = datetime(2027, 1, 16, 0, 0, tzinfo=CT_TZ)

# Account defaults (simulated USD only — no real funds, wallets, or keys)
# EPOCH_RESET_ENABLED starts epoch 2 at $500 and leaves epoch-1 rows in the DB for learning.
EPOCH_RESET_ENABLED = True
ACCOUNT_EPOCH = 2
STARTING_BALANCE_USD = 500.0
LEGACY_STARTING_BALANCE_USD = 100.0

# Faster loop. Set FAST_CYCLES_ENABLED False to restore the 15-minute cadence.
FAST_CYCLES_ENABLED = True
ENTRY_CYCLE_SECONDS = 270  # Full screens every 4.5 minutes; exits still poll every 45s.
EXIT_POLL_SECONDS = 45
PUBLISH_MIN_SECONDS = 120
PUBLISH_MAX_SECONDS = 300

# Wider scout (PR #10). Set WIDE_SCOUT_ENABLED False to scan one page of trending + new pools.
WIDE_SCOUT_ENABLED = True
SCOUT_TARGET_POOLS = 100

# Entry universe filters
MIN_POOL_AGE_HOURS = 2.0        # Older-pool floor. Early discovery uses its own floor.
MAX_POOL_AGE_DAYS = 14.0        # Focus on active recent memecoin/token pools
MIN_LIQUIDITY_USD = 25_000.0
MIN_VOLUME_24H_USD = 50_000.0
MIN_VOLUME_1H_USD = 5_000.0
MAX_SCOUT_CANDIDATES = 10       # Shortlist size after the wider pool scan

# Earlier discovery: pools about 20-30 minutes old, including new-pool feeds.
EARLY_DISCOVERY_ENABLED = True
EARLY_MIN_AGE_HOURS = 20.0 / 60.0
EARLY_MAX_AGE_HOURS = 2.0
EARLY_MIN_LIQUIDITY_USD = 15_000.0
EARLY_MIN_VOLUME_1H_USD = 2_000.0
EARLY_MIN_BUY_RATIO_1H = 0.55
EARLY_MAX_SINGLE_HOLDER_PCT = 10.0
EARLY_MAX_TOP5_HOLDERS_PCT = 35.0
EARLY_MIN_LP_LOCKED_PCT = 80.0

# Excluded base tokens (majors / stables)
EXCLUDED_MINTS = {
    "So11111111111111111111111111111111111111112",   # WSOL
    "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",  # USDC
    "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB",  # USDT
    "mSoLzYCxHdYgdzU16g5QSh3i5K3z3KZK7ytfqcJm7So",   # mSOL
    "J1toso1uCk3RLmjorhTtrVwY9HJ7X8V9yYac6Y7kGCPn",  # jitoSOL
    "bSo13r4TkiE4KumL71LsHTPpL2euBYLFx6h9HP3piy1",   # bSOL
    "USD1ttGY1N17NEEHLmELoaybftRBUSErhqYiQzvEmuB",   # USD1
}
EXCLUDED_SYMBOLS = {"SOL", "WSOL", "USDC", "USDT", "MSOL", "JITOSOL", "BSOL", "USD1", "WBTC", "WETH"}

# RUG safety thresholds
MAX_RUGCHECK_SCORE_NORM = 45    # RugCheck normalized 0-100 (lower is safer)
MAX_SINGLE_HOLDER_PCT = 15.0    # Max % held by any single non-pool holder
MAX_TOP5_HOLDERS_PCT = 45.0     # Max % held by top 5 non-pool holders

# WHALE thresholds
WHALE_MIN_TRADE_USD = 1_000.0
WHALE_DUMP_RATIO = 1.6          # Sell/Buy ratio above which whale flow is bearish
WHALE_DUMP_MIN_SELL_USD = 3_000.0

# SIGNAL thresholds
SIGNAL_MIN_BUY_RATIO_1H = 0.52
SIGNAL_MIN_1H_CHANGE_PCT = 1.0
SIGNAL_MAX_1H_CHANGE_PCT = 65.0
SIGNAL_MAX_LAST_BAR_DROP_PCT = -8.0
SIGNAL_MIN_SCORE = 60

# Smart-money entry boost. Flag only when False.
SMART_MONEY_ENTRY_BOOST = True
SMART_BOOST_POINTS = 12
SMART_BOOST_WALLETS_24H = 3
SMART_BOOST_WALLETS_2H = 2
SMART_COVER_MINUTES = 45
# Ignore receipts below this spend. Live $0 and sub-dollar rows were transfers, not buys.
MIN_SMART_BUY_USD = 10.0

# Hype proxies. The desk cannot read X.
HYPE_SIGNAL_ENABLED = True
HYPE_BOOST_POINTS = 8
HYPE_TRENDING_POINTS = 6
HYPE_ACCEL_POINTS = 6

# RISK limits (hard veto)
MAX_POSITION_PCT = 0.10         # Max 10% of equity per trade
MIN_POSITION_USD = 5.0
MAX_OPEN_POSITIONS = 3
DAILY_LOSS_LIMIT_PCT = 0.10     # Pause entries if daily P&L <= -10%
TOKEN_COOLDOWN_HOURS = 4.0

# SNIPER simulated execution costs
DEX_FEE_BPS = 30.0              # 0.30% AMM swap fee
BASE_SLIPPAGE_BPS = 25.0        # 0.25% minimum slippage
NETWORK_FEE_USD = 0.02          # Simulated Solana priority + base fee

# EXIT rules
STOP_LOSS_PCT = 0.12            # -12% hard stop-loss
TAKE_PROFIT_PCT = 0.25          # +25% take-profit target
TRAILING_ACTIVATE_PCT = 0.12    # Activate trailing stop at +12% gain
TRAILING_DISTANCE_PCT = 0.08    # Trail 8% below peak price
TIME_STOP_HOURS = 12.0          # Close after 12 hours if neither stop/target hit

# Learning / repeat-loss block. Set False to restore the pre-backtest entry rules.
TOKEN_REPEAT_LOSS_BLOCK = True
TOKEN_REPEAT_LOSS_COUNT = 2     # Block after this many losing closes
TOKEN_REPEAT_LOSS_HOURS = 24.0  # ...within this window
TOKEN_SESSION_LOSS_BLOCK = False  # Backtest did not support a session-long ban after 3 losses
TOKEN_SESSION_LOSS_COUNT = 3
LEARNING_GATE_ENABLED = True
LEARNING_MIN_TRADES = 8
LEARNING_MIN_WIN_RATE = 0.40

MISSED_MOVERS_ENABLED = True
