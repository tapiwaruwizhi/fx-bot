# FX Bot

Backend (Python / FastAPI) that pulls FX news, prices, technical signals and an economic calendar, and can trade a demo MT5 account; Flutter web app that shows it live over WebSocket.

- **Backend:** Render (`backend/`), auto-deploys on push to `main`
- **Frontend:** Vercel (`frontend/`), auto-deploys on push to `main`

## Structure

```
fx-bot/
├── .gitattributes             keeps *.sh files with LF line endings
├── backend/
│   ├── main.py                FastAPI app (REST + /ws) and refresh scheduler
│   ├── config.py              pairs, feeds, refresh cadence, MT5 / auto-trade settings
│   ├── models.py              Pydantic schemas
│   ├── services/
│   │   ├── news.py            RSS aggregation
│   │   ├── sentiment.py       currency-aware headline sentiment
│   │   ├── news_ai.py         Claude judges new headlines (optional)
│   │   ├── advisor.py         weekly Claude review that suggests changes (optional)
│   │   ├── emailer.py         sends the advisor's email over SMTP
│   │   ├── news_guard.py      event blackout, sentiment filter, calendar history
│   │   ├── market_data.py     daily ECB rates via Frankfurter (fallback data source)
│   │   ├── prices.py          live MT5 ticks, else Frankfurter
│   │   ├── strategies.py      sma_rsi / trend / breakout / meanrev (shared with backtest)
│   │   ├── signals.py         runs the chosen strategy on MT5 bars
│   │   ├── calendar.py        ForexFactory weekly economic calendar
│   │   ├── mt5_client.py      MetaTrader 5 connection, rates, orders
│   │   ├── trader.py          strategy decisions -> demo-only MT5 orders
│   │   ├── pause.py           overnight pause (sell.ps1 --night)
│   │   ├── market_hours.py    trading window (weekend, first/last hours)
│   │   └── performance.py     live trade stats
│   ├── backtest.py            strategy comparison on MT5 history
│   ├── close_trades.py        closes the bot's open trades on request
│   ├── run_bot.py             unattended runner (logs to logs/)
│   ├── requirements.txt
│   └── .env.example
└── frontend/
    ├── pubspec.yaml
    ├── vercel.json            Vercel build settings
    ├── vercel-build.sh        downloads Flutter and builds the web app on Vercel
    ├── lib/
    │   ├── main.dart
    │   ├── api.dart           REST + WS client (backend URL from --dart-define=API_URL)
    │   ├── models.dart
    │   ├── screens/dashboard.dart
    │   └── widgets/           price grid, news, signals, calendar
    └── web/index.html
```

## Data sources

| Data | Source | Notes |
|---|---|---|
| News | Investing.com, FXStreet, DailyFX, ForexLive RSS | free, no key |
| Prices | MT5 live ticks when connected, else Frankfurter (ECB) | ECB is one rate per business day |
| Signals | computed locally from MT5 bars or ECB daily history | |
| Calendar | ForexFactory weekly JSON (`nfs.faireconomy.media`) | current week only, no "actual" values |

## Run locally

### Backend

```powershell
cd backend
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env
python main.py             # http://localhost:8000
```

Endpoints: `/health`, `/api/snapshot`, `/api/news`, `/api/prices`, `/api/signals`, `/api/calendar`, `/api/account`, `/api/stats`, `/api/sentiment`, `/ws`. `/health` reports how many items each source has, which is the quickest way to spot a broken source.

### MetaTrader 5 (optional, Windows only)

With an MT5 terminal (e.g. ADS Securities) installed on the same machine, set in `backend/.env`:

```
MT5_ENABLED=true
MT5_LOGIN=<demo account number>
MT5_PASSWORD=<demo password>
MT5_SERVER=<server name from the MT5 login dialog>
MT5_PATH=C:\Program Files\ADS Securities MT5 Terminal\terminal64.exe
```

Prices then come from live MT5 ticks and signals from MT5 bars (`MT5_TIMEFRAME`, default H1). `/api/account` shows balance, equity and open positions.

Auto-trading (`AUTO_TRADE_ENABLED=true`) is off by default and **only trades on demo accounts** — it refuses to send orders if the logged-in account isn't a demo. It also needs **Algo Trading** switched on in the MT5 toolbar. Orders are tagged with `MT5_MAGIC`, one position per pair. It opens no new trades on the weekend, in the first `AUTO_TRADE_SKIP_AFTER_OPEN_HOURS` (default 2) after the Sunday open, or in the last `AUTO_TRADE_STOP_BEFORE_CLOSE_HOURS` (default 2) before the Friday close; `/health` shows the current trading window. See `services/trader.py` for the rules.

This can't run on Render/Linux: the MetaTrader5 package needs the Windows terminal next to it. Without MT5 the backend falls back to Frankfurter.

### Strategies

`STRATEGY` in `.env` picks what the bot trades (`services/strategies.py`, shared with the backtest):

| Strategy | Idea | Stops |
|---|---|---|
| `sma_rsi` | Original: SMA(20/50) gap + RSI extremes, in the market almost always | fixed pips |
| `trend` | SMA(20/50) crossover, only with the long trend (SMA 200) and ADX above a minimum | ATR multiples |
| `breakout` | First close outside the Asian-session range around the London open; one trade per pair per day, flat by evening. Needs `MT5_TIMEFRAME=M15` or `H1` | range / reward-risk |
| `meanrev` | Fade the first close outside the Bollinger band when ADX is low; target the average | ATR stop |

Trend, breakout and meanrev signal on one bar and are traded once. Use a timeframe of M15 or longer (signals refresh every 15 minutes).

### News awareness

- **Event blackout** (on by default): no new trade on a pair from 30 min before to 30 min after a high-impact calendar event for either currency (`NEWS_BLACKOUT_*`). Open trades are left alone.
- **Currency-aware sentiment**: each headline is scored per currency ("Dollar falls as euro rallies" = USD -1, EUR +1), weighted towards recent news. `/api/sentiment` shows scores per currency and pair plus upcoming high-impact events. It is keyword matching, so a rough gauge only. `NEWS_SENTIMENT_FILTER=true` makes the bot skip trades against it (off by default; can't be backtested).
- **AI news analyst** (off by default, see below): Claude judges each new headline instead of the keyword gauge.
- Calendar events are saved to `backend\data\calendar_history.json` as they are seen, so future backtests can replay the blackout.

`/health` shows the active strategy, the trading window and which pairs are currently blacked out.

### AI news analyst

Every 5 minutes, headlines younger than an hour that haven't been judged yet go to Claude in batches. For each one it says whether it matters for FX, which currencies it moves and how strongly, the impact (low / medium / high), and whether it was scheduled (a data release, a planned meeting) or a surprise.

- Claude's scores replace the keyword scores in `/api/sentiment`, so the sentiment filter uses them too. Each headline in `/api/news` gets an `ai` field with the judgment and the old keyword scores.
- `NEWS_AI_SHOCK_BLACKOUT=true` (off by default) blocks new trades on a currency's pairs for 30 min after an unscheduled high-impact headline, such as surprise intervention.
- Every judgment and every request's cost goes to `backend\logs
ews_ai.jsonl`. This can't be backtested, so the log is how to check it against what prices did.
- Spending stops for the rest of the UTC day at `NEWS_AI_DAILY_BUDGET_USD` (default $1, far more than a day on Haiku 5.5 costs). `/api/sentiment` shows today's spend and the last error under `ai_analyst`.

To switch it on:

1. Create an API key at https://platform.claude.com (Settings, API keys) and add credit to the account.
2. In `backend\.env` set `ANTHROPIC_API_KEY=...` and `NEWS_AI_ENABLED=true`. Optionally pick the model with `NEWS_AI_MODEL` (default `claude-haiku-5-5`, the cheapest; `claude-sonnet-5-5` and `claude-opus-5-5` judge better but cost 20 to 40 times more).
3. Restart the bot.

Rough cost at about 400 new headlines a day (one request every 5 minutes): Opus 5.5 $2 to $3 a day, Sonnet 5.5 $1 to $1.50, Haiku 5.5 under $0.10. The real figure is in the log after the first day.

### Backtest and live stats

`backend\backtest.py` replays the bot's rules over MT5 price history with the same strategy code and compares strategies and settings. It only reads history; it never places orders. MT5 must be open (or use `--offline` with cached data).

```powershell
cd backend
.venv\Scripts\python.exe backtest.py                              # all strategies, default grids
.venv\Scripts\python.exe backtest.py --strategies trend,meanrev --timeframes H1,H4
.venv\Scripts\python.exe backtest.py --offline --keep-spikes      # raw data, no bad-tick repair
.venv\Scripts\python.exe backtest.py --offline --walk-forward 4   # + out-of-sample check
.venv\Scripts\python.exe backtest.py --offline --profiles         # conservative / neutral / aggressive + timing
.venv\Scripts\python.exe backtest.py --help
```

Results print as a table (sorted by profit; `<-` marks your current `.env` settings) and are saved to `backend\backtests\`. Trust a setting only if `profit_factor` is above about 1.2 with 100+ trades and both `1st_half` and `2nd_half` are positive.

`--walk-forward N` checks whether picking the best setting actually works, rather than being luck. The test period is cut into N+1 equal chunks; for each of the last N chunks it picks the most profitable setting on all the data *before* that chunk, then scores it on the chunk, which it hasn't seen. It does this per strategy, across all strategies (`ALL`), and for your current `.env` setting held fixed. The `oos_` (out-of-sample) columns are the honest numbers; they are saved to `*_walkforward.csv`. A strategy worth trading should have `oos_profit_factor` above about 1.2 and most folds positive.

`--profiles` runs the three risk profiles in `backend\services\profiles.py` side by side instead of the strategy sweep:

| Profile | Timeframe | Settings (meanrev) | Lots | Max open | Daily stop |
|---|---|---|---|---|---|
| `conservative` | H1 | 2.5 sd bands, only when ADX < 25, stop 3 x ATR | 0.02 | 4 | no new trades after 2 losers in a UTC day |
| `neutral` | H1 | 2 sd bands, no ADX filter, stop 2 x ATR (the original meanrev rules) | 0.02 | 6 | - |
| `aggressive` | M15 | 2 sd bands, no ADX filter, stop 3 x ATR | 0.03 | 6 | - |

It prints each profile's results, its profit in equal time slices (`fold_profits`), and `profit/drawdown`, which is the fair comparison because the lot sizes differ. It then breaks each profile's trades down by session, weekday and UTC hour. A slot is marked `avoid` only if it lost money in both halves of the period, and `strong` only if it made money in both with profit factor 1.3 or more. Trade lists and timing tables are saved per profile. Add `--extra-spread 1` to see how each profile copes with higher costs.

Data caveats the backtest handles and reports:
- **Sparse history**: MT5 often holds about one bar per day for older dates. That part is dropped, so the tested period can be shorter than `--days`. To get more, open the chart in MT5 and scroll back (Home key).
- **Bad ticks**: demo feeds print impossible prices for a bar or two. They are clipped and counted ("repaired N bars"). If more than about 0.5% of bars need repair, don't trust the results, especially for `meanrev`, which profits from fake spikes. The news blackout and sentiment filter can't be backtested (no historical news).

`/api/stats?days=30` reports the bot's real closed demo trades from MT5: win rate, average win/loss, profit factor, results per pair and how trades closed (sl / tp / bot).

### Risk profiles live

`AUTO_TRADE_PROFILES=conservative,neutral,aggressive` in `.env` makes the bot trade all three profiles at once on the demo account. Each runs on its own timeframe with its own lots, position limit and daily loss stop, and tags its orders with its own magic number: neutral keeps `MT5_MAGIC` (so it still manages trades opened before profiles were switched on), conservative is `MT5_MAGIC + 1` and aggressive `MT5_MAGIC + 3`. A profile only ever closes its own positions, so two profiles can hold the same pair; this needs a hedging account (ADSS demo is). `/health` lists the active profiles. Leave the setting empty to go back to the single `STRATEGY` setup.

### Daily review

Just after midnight UTC the bot reviews the day before, one row per profile: trades closed, wins, losses, net profit and the account balance. It compares the last 30 days with the profile's backtest and adds a note when they drift apart: profit factor under 1, win rate 10+ points below the backtest, or a drawdown deeper than the backtest's worst, each with a suggested action. It only judges once a profile has 30 trades in the window, and it ignores trades opened before the profile went live (`live_since` in `services/profiles.py`). If the bot was off at midnight it catches up on the previous day at start-up; the balance is then the balance at that time.

Rows go to `backend\logs\daily_results.csv`, and to the Google Sheet's "Daily Results" tab when it is set up (below). Each run also looks back 30 days: it adds days missed while the PC or bot was off, corrects rows whose numbers have changed, and retries failed uploads. `/api/review?day=2026-12-03` previews a day without saving it.

### Google Sheets

The bot writes with a Google service account: a robot Google account with its own key file. To set it up once:

1. Go to https://console.cloud.google.com, create a project (e.g. "fx-bot"), then open **APIs & Services → Library**, search for **Google Sheets API** and click **Enable**.
2. Open **IAM & Admin → Service Accounts → Create service account**. Give it a name such as `fx-bot-sheets`; it needs no roles. Click **Done**.
3. Click the new service account, open **Keys → Add key → Create new key → JSON**. A `.json` file downloads. Treat it like a password.
4. Move it to `backend\secrets\google-service-account.json`. The `secrets` folder is in `.gitignore`.
5. Open the JSON file, copy the `client_email` value (it ends in `iam.gserviceaccount.com`), then share the Google Sheet with that address as **Editor**.
6. In `backend\.env` set `GOOGLE_SHEET_ID` (the long ID in the sheet's URL, between `/d/` and `/edit`) and `GOOGLE_SERVICE_ACCOUNT_FILE=secrets/google-service-account.json`.

Check it from `backend`:

```powershell
.venv\Scripts\python.exe -c "from services import sheets, reviewer; print(sheets.check()); print(reviewer.sync_sheet(), 'rows written')"
```

It prints `ok: 'Forex' as fx-bot-sheets@...` and copies any days already in the CSV to the sheet. Restart the bot afterwards; `/health` shows the same status under `google_sheets`.

### Weekly AI advisor

Every Saturday at 08:00 UTC (after the Friday close) Claude Opus 5.5 reviews the last 30 days: each profile's live results next to its backtest, results by pair, session, weekday, direction and exit reason, the daily review rows, and how often the news analyst's calls matched the price move over the next two hours. It returns up to five suggestions, each with the exact setting to change, the evidence, a confidence level and the risk. When there isn't enough data it says so.

Nothing is changed automatically. The suggestions are emailed to you, added to the sheet's Suggestions tab with Status "New" (set it to Accepted, Rejected or Applied), and saved to `backend\logsdvice\<date>.md`. A run costs about $0.04.

Set `ADVISOR_ENABLED=true` in `backend\.env`. For the email, using Gmail:

1. Turn on 2-step verification for the Google account.
2. Create an app password at https://myaccount.google.com/apppasswords.
3. In `backend\.env` set `SMTP_USER=<your Gmail address>` and `SMTP_PASSWORD=<the app password>` (and `EMAIL_TO` to send somewhere else).
4. Restart the bot. `/health` shows the advisor's schedule and where email goes.

To run it now: `cd backend` then `.venv\Scripts\python -m services.advisor` (add `--no-email` to skip the email).

### Run at Windows logon

`scripts\install-startup.ps1` registers a scheduled task, "FX Bot", that runs `scripts\start-bot.ps1` one minute after you log in, and one minute after the PC wakes from sleep if the bot isn't already running (so a bot you stopped with `stop-bot.ps1` comes back on the next wake or login; `-Uninstall` prevents that). The launcher opens the MT5 terminal (from `MT5_PATH`) if it isn't running, waits 30 s for it to log in, then runs the backend via `backend\run_bot.py` on `http://127.0.0.1:8000` and restarts it if it stops.

```powershell
powershell -ExecutionPolicy Bypass -File scripts\install-startup.ps1 -StartNow   # install + start now
powershell -ExecutionPolicy Bypass -File scripts\stop-bot.ps1                     # stop the bot (MT5 stays open)
powershell -ExecutionPolicy Bypass -File scripts\install-startup.ps1 -Uninstall  # remove the task
```

Log: `backend\logs\bot-YYYY-MM-DD.log`. The task runs in your desktop session (MT5 needs one), so it starts when you log in, not at power-on.

### Close trades yourself

```powershell
powershell -ExecutionPolicy Bypass -File scripts\sell.ps1           # close everything the bot holds
powershell -ExecutionPolicy Bypass -File scripts\sell.ps1 EURUSD    # only this pair (or several)
powershell -ExecutionPolicy Bypass -File scripts\sell.ps1 --list    # only show open trades
```

It shows each open trade with its current profit and asks before closing (`--yes` skips the question). Demo accounts only, and trades you opened yourself in MT5 are left alone. The bot keeps running and can open new trades on its next signal; use `--night` if you don't want that.

At bedtime:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\sell.ps1 --night         # close everything, no new trades until 06:00
powershell -ExecutionPolicy Bypass -File scripts\sell.ps1 --night 07:30   # the same, until 07:30
powershell -ExecutionPolicy Bypass -File scripts\sell.ps1 --resume        # changed your mind: trade again now
```

Then let the PC sleep. Once that time has passed the bot trades again by itself, as soon as the PC is awake and MT5 has live prices. Waking the PC earlier doesn't restart trading. `/health` shows the pause under `trading_window`.

### Frontend

```powershell
cd frontend
flutter pub get
flutter run -d chrome --dart-define=API_URL=http://localhost:8000
```

Without `API_URL` the app defaults to `http://localhost:8000`.

## Deploy

**Render (backend):** Web Service, root directory `backend`, build `pip install -r requirements.txt`, start `uvicorn main:app --host 0.0.0.0 --port $PORT`, env var `PYTHON_VERSION=3.11.9`. Optionally set `CORS_ORIGINS=["https://<your-app>.vercel.app"]`. MT5 is skipped automatically on Render (Linux).

**Vercel (frontend):** root directory `frontend`, framework preset "Other". Env vars `API_URL` (the Render URL, no trailing slash) and `FLUTTER_VERSION` (e.g. `3.47.2`). Settings come from `vercel.json`.

## Notes

- **News sentiment** is a keyword lexicon unless the AI news analyst is on.
- **Signals** are placeholders (SMA cross, RSI). Add MACD, ATR breakouts, price action etc. in `services/signals.py`.
- **WebSocket** pushes typed messages (`snapshot`, `news`, `prices`, `signals`, `calendar`, `trades`) each time a refresh job runs.

## Next steps

1. Show MT5 account, positions and auto-trades in the dashboard (`/api/account` and the `trades` WebSocket message already exist).
2. After a few weeks of `news_ai.jsonl`, check whether Claude's calls lined up with price moves before letting them filter trades.
3. Pair filtering + watchlist persistence.
4. Backtest strategies before trusting the auto-trader.
