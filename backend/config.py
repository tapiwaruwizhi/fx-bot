"""Configuration for the FX bot backend."""
from pydantic_settings import BaseSettings
from typing import List


class Settings(BaseSettings):
    # API
    host: str = "0.0.0.0"
    port: int = 8000
    cors_origins: List[str] = ["*"]  # tighten in production

    # Major pairs we track by default
    fx_pairs: List[str] = [
        "EURUSD",
        "GBPUSD",
        "USDJPY",
        "AUDUSD",
        "USDCAD",
        "USDCHF",
        "NZDUSD",
        "EURJPY",
        "GBPJPY",
        "EURGBP",
    ]

    # News sources (RSS). Fastest first; checked 2026-12-02 (DailyFX is gone,
    # investing.com news_285 and fxstreet /rss/news were slow or flaky).
    news_feeds: List[str] = [
        "https://www.fxstreet.com/rss",                          # FXStreet, all news (~3-5 min apart)
        "https://www.actionforex.com/feed/",                     # ActionForex (~8 min apart)
        "https://investinglive.com/feed",                        # InvestingLive (was ForexLive)
        "https://www.investing.com/rss/news_1.rss",              # Investing.com forex news
        # Google News search: headlines from many outlets, past hour only
        "https://news.google.com/rss/search?q=forex+OR+%22central+bank%22+OR+%22rate+decision%22"
        "+OR+%22dollar+index%22+OR+EUR%2FUSD+OR+USD%2FJPY+OR+GBP%2FUSD+when:1h"
        "&hl=en-US&gl=US&ceid=US:en",
        # Central banks: rare, but the most market-moving
        "https://www.federalreserve.gov/feeds/press_all.xml",
        "https://www.ecb.europa.eu/rss/press.html",
        "https://www.bankofengland.co.uk/rss/news",
    ]

    # Refresh cadence (seconds)
    news_refresh_secs: int = 300      # 5 min
    signals_refresh_secs: int = 900   # 15 min
    prices_refresh_secs: int = 600    # 10 min (source is daily ECB rates)
    calendar_refresh_secs: int = 1800 # 30 min (be polite to ForexFactory feed)

    # Optional API keys (set in .env)
    newsapi_key: str = ""
    finnhub_key: str = ""

    # MetaTrader 5 (Windows only; terminal must be installed on this machine)
    mt5_enabled: bool = False
    mt5_login: int = 0
    mt5_password: str = ""
    mt5_server: str = ""              # exactly as shown in the MT5 login dialog
    mt5_path: str = ""                # optional: full path to terminal64.exe
    mt5_symbol_suffix: str = ""       # e.g. ".r" if the broker's symbols are EURUSD.r
    mt5_timeframe: str = "H1"         # bars used for signals: M15, M30, H1, H4, D1
    mt5_magic: int = 20260930         # tags orders placed by this bot
    mt5_deviation_points: int = 20    # max slippage

    # Auto-trading (demo accounts only; see services/trader.py)
    auto_trade_enabled: bool = False
    auto_trade_volume: float = 0.01   # lots
    auto_trade_sl_pips: float = 30
    auto_trade_tp_pips: float = 60
    auto_trade_min_score: float = 0.5
    auto_trade_max_positions: int = 3
    auto_trade_skip_after_open_hours: float = 2    # no new trades for this long after the Sunday open
    auto_trade_stop_before_close_hours: float = 2  # no new trades this close to the Friday close
    auto_trade_rank_by_score: bool = False  # give free position slots to the strongest signals first
    # Risk profiles to run side by side (services/profiles.py), e.g. "conservative,neutral,aggressive".
    # Each trades under MT5_MAGIC + its offset with its own timeframe, lots and limits.
    # Empty = the single STRATEGY / AUTO_TRADE_* setup above.
    auto_trade_profiles: str = ""

    # Daily profit and loss review (services/reviewer.py). Runs just after midnight UTC
    # for the day before; always written to logs/daily_results.csv.
    daily_review_enabled: bool = True
    # Google Sheets: the spreadsheet ID from its URL, and the service account's JSON key file.
    # Share the sheet with the service account's email (Editor). Leave empty to skip.
    google_sheet_id: str = ""
    google_service_account_file: str = ""

    # Strategy (see services/strategies.py): sma_rsi | trend | breakout | meanrev
    strategy: str = "sma_rsi"
    trend_filter_len: int = 200       # long-trend SMA length (bars)
    trend_adx_min: float = 20         # minimum ADX(14) to take a crossover
    trend_atr_sl: float = 2.0         # stop loss = this x ATR(14)
    trend_atr_tp: float = 4.0         # take profit = this x ATR(14)
    breakout_asia_start_utc: int = 0  # Asian range is measured between these UTC hours
    breakout_asia_end_utc: int = 7
    breakout_entry_end_utc: int = 10  # breakouts after this hour are ignored
    breakout_exit_hour_utc: int = 20  # close breakout trades at this hour
    breakout_rr: float = 1.5          # take profit = this x the stop distance
    meanrev_band_k: float = 2.0       # Bollinger band width in standard deviations
    meanrev_adx_max: float = 25       # only fade when ADX(14) is below this (100 = no filter)
    meanrev_atr_sl: float = 2.0       # stop loss = this x ATR(14); take profit = back at SMA(20)

    # News awareness (see services/news_guard.py)
    news_blackout_enabled: bool = True
    news_blackout_before_min: int = 30
    news_blackout_after_min: int = 30
    news_blackout_impacts: str = "high"   # comma list: high,medium,low
    news_sentiment_filter: bool = False   # skip trades against recent headline sentiment
    news_sentiment_threshold: float = 0.3

    # AI news analyst (see services/news_ai.py). Off unless enabled and a key is set.
    anthropic_api_key: str = ""
    news_ai_enabled: bool = False
    news_ai_model: str = "claude-haiku-5-5"
    news_ai_daily_budget_usd: float = 1.0   # stop calling Claude for the rest of the UTC day past this
    news_ai_max_age_min: int = 60           # only headlines younger than this are sent
    # No new trades on a currency's pairs for this long after an unscheduled high-impact
    # headline (a surprise intervention, emergency cut...). Off by default.
    news_ai_shock_blackout: bool = False
    news_ai_shock_blackout_min: int = 30

    # Weekly AI advisor (see services/advisor.py): suggests changes, never applies them
    advisor_enabled: bool = False
    advisor_model: str = "claude-opus-5-5"
    advisor_day: str = "sat"          # day of week (UTC) it runs: mon..sun
    advisor_hour_utc: int = 8
    advisor_days: int = 30            # how far back it looks

    # Email (services/emailer.py), e.g. Gmail with an app password
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    email_to: str = ""                # default: smtp_user

    class Config:
        env_file = ".env"


settings = Settings()
