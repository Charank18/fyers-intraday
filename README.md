# fyers-intraday

A risk-managed **intraday** trading system for **NSE equities through Fyers**, built for an
Indian DEMAT + trading account. Opening-range breakout strategy, hard risk limits, paper
trading, and a backtester that charges real Indian statutory costs.

> **It does not, and cannot, guarantee 10% profit per day.** Read the next section before
> reading anything else. This repo is engineering, not a money printer.

---

## 1. The 10%-per-day question

You asked for at least 10% profit per day. That is not a target a software project can
deliver, and any repo, course or Telegram group claiming it is lying to you. The arithmetic
is not subtle — ₹1,00,000 compounded at 10% per trading day:

| Trading days | Capital      |
|-------------:|-------------:|
| 10           | ₹2.6 lakh    |
| 20           | ₹6.7 lakh    |
| 50           | ₹1.17 crore  |
| 100          | ₹137 crore   |
| 250 (1 year) | ₹2,230 lakh crore ≈ 6× India's GDP |

Even **1% per day** compounds to about **12× per year**, which would make you one of the
best traders alive. The best long-only funds on earth do 15–25% per **year**. Renowned
intraday traders run 30–80% per year *gross* and sleep badly.

Where the money actually goes, measured by this repo's own engine on 219 intraday trades
with ₹1 lakh positions:

```
total charges+slip        17,687.71     <- 17.7% of capital, over 60 trading days
```

Roughly **₹80 per round trip** on a ₹1 lakh position, before you are right about direction
once. A strategy that trades 4 times a day needs to beat ~0.3% of costs *daily* just to
break even. That is the real constraint you are fighting, not the entry rule.

**What this repo does instead:** it gives you a system whose *expectancy* you can measure
honestly, whose maximum daily loss is capped in code, and which refuses to trade when the
day is already lost. A realistic good outcome is **0.05–0.2% net per day on capital in a
favourable regime, with losing weeks**. That is a real, investable result. 10%/day is not.

---

## 2. What is in the box

| Area | What you get |
|---|---|
| Broker | Fyers API v3: auth-code flow, token cache, history, quotes, funds, positions, market/SL-M orders, rate-limit-aware retries |
| Strategy | 5-minute opening-range breakout with VWAP, EMA trend and volume confirmation; long **and** short; ATR stop, R-multiple target, break-even trail |
| Risk | Fixed-fractional sizing, exposure cap, daily loss stop, daily profit target, trade cap, hard 15:12 square-off |
| Execution | `paper` mode (live data, simulated fills) and `live` mode (real `INTRADAY` orders + protective SL-M), one engine for both |
| Backtest | Event-driven, next-bar-open entries, gap-aware stop/target fills, stop-first pessimism on ambiguous bars, all NSE intraday charges + slippage |
| Data | 100-day chunked Fyers history, local CSV cache, CSV-dir loader, and a clearly-labelled synthetic generator for credential-free testing |
| Tests | 25 pytest cases over indicators (no lookahead), costs, sizing, daily limits, and backtest invariants |

**Not included, deliberately:** options selling, futures, leverage beyond your broker's MIS
limit, martingale, "AI signals", or anything that promises a return.

---

## 3. Strategy rules (complete)

Per symbol, per session, on 5-minute candles:

1. **Opening range** = high/low of the first 15 minutes (09:15–09:25).
2. **Skip the day** if the range is narrower than `min_range_pct` (not enough movement to
   pay costs) or wider than `max_range_pct` (stop would be too far).
3. **Long trigger** — a candle *closes* above the range high, with:
   - `ema(9) > ema(21)`, and
   - close above session VWAP, and
   - volume ≥ `1.2 ×` its 20-candle average.
4. **Short trigger** — mirror image below the range low.
5. **Entry** — next candle's open in backtests; current price in live/paper. The decision
   never sees the future; `tests/` asserts this.
6. **Stop** = entry ∓ `1.0 × ATR(14)`. **Target** = entry ± `1.8 ×` initial risk.
7. **Break-even** — once 0.8R in profit, the stop moves to entry. If price then closes back
   through VWAP, the trade is closed (trend invalidated).
8. **Square off** at 15:12. Nothing is carried overnight — this is MIS only.

Entries are allowed 09:30–14:30 only, max `max_open_positions` (default 1) at a time, max
4 trades per day.

---

## 4. Risk controls

These are enforced in code, not in a spreadsheet:

- **Per-trade risk** `0.5%` of equity. Position size = `min(risk budget / stop distance,
  exposure cap / price)`. A stop-out costs ~₹500 on ₹1 lakh.
- **Exposure cap** 20% of intraday buying power — MIS leverage is never fully deployed.
- **Daily loss stop** at −2%: no new entries, and the loop exits.
- **Daily profit target** at +3%: the day is banked and the bot stops. This exists because
  giving back a good morning is how most intraday accounts die.
- **Trade cap** 4/day, **hard square-off** 15:12.
- Live mode refuses to start without `--yes`.

Change these in `config.yaml` — but raising them is how accounts get destroyed, not how
returns appear.

---

## 5. Quickstart

```bash
# Python 3.10+ (3.11 recommended). On this machine:
/opt/homebrew/bin/python3.11 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp config/config.example.yaml config.yaml    # then edit universe / capital

# Nothing needs credentials yet:
python -m trading.cli status
python -m trading.cli backtest --demo --days 60     # synthetic data, plumbing only
pytest -q                                            # 25 tests
```

### Connect your Fyers account

1. Activate the **Algo trading app** at <https://fyers.in/web/api-dashboard/user-apps>
   with the **Redirect URI** `https://trade.fyers.in/api-login/redirect-uri/index.html`,
   **Order placement** + **Market data** permissions, and a **static IP address**
   (mandatory for order placement — see section 8). The new app is type 200, so its
   App ID ends in `-200`; old `-100` apps are data-only and cannot place orders.
2. Put `client_id` and `secret_key` in `config.yaml`, or export them:
   ```bash
   export FYERS_CLIENT_ID="XXXXXXXX-200"
   export FYERS_SECRET_KEY="..."
   ```
3. Log in once per trading day (Fyers tokens expire daily):
   ```bash
   python -m trading.cli auth
   ```
   Open the printed URL, log in, copy `auth_code` from the redirect URL, paste it. The token
   is saved to `state/token.json` with `0600` permissions and is gitignored.
4. Cache real candles and backtest them:
   ```bash
   python -m trading.cli fetch --days 120
   python -m trading.cli backtest --days 120 --capital 100000
   ```
5. **Paper trade for at least 30 sessions** with live data:
   ```bash
   python -m trading.cli paper
   ```
6. Only then, if the paper results are positive after costs:
   ```bash
   python -m trading.cli live --yes     # real money
   ```

### Commands

| Command | Purpose |
|---|---|
| `auth` | exchange auth code → access token (daily) |
| `status` | config, universe, token presence |
| `fetch --days N` | download and cache candles |
| `backtest --demo` | synthetic data, no credentials |
| `backtest --days N [--csv DIR]` | real data simulation |
| `paper [--symbols A,B]` | live data, simulated fills |
| `live --yes` | real orders via Fyers |

---

## 6. Configuration

Everything lives in `config.yaml` (gitignored). See `config/config.example.yaml` for the
full, commented set. The important ones:

```yaml
capital: 100000          # your real intraday buying power, not your net worth
mode: paper              # paper | live
universe:                # liquid NSE cash-market names only
  - NSE:RELIANCE-EQ
risk:
  risk_per_trade_pct: 0.5
  daily_loss_limit_pct: 2.0
  daily_profit_target_pct: 3.0
  intraday_leverage: 5.0  # confirm your actual MIS multiplier in the Fyers app
session:
  entry_start: "09:30"
  entry_cutoff: "14:30"
  square_off: "15:12"
```

---

## 7. Honest limitations

**Backtest limitations.** 5-minute OHLC bars only: no tick data, no order-book depth, no
partial fills, no circuit-limit halts, no brokerage outages. Slippage is a flat 2 bps. A
single symbol's signal is assumed fillable at one price. Results on synthetic data are
meaningless by construction. A profitable backtest is a **hypothesis**, not evidence.

**Live limitations.** The loop polls closed candles over REST once per candle. It is not a
websocket, so a fill can be a few seconds late and the process must be running. If the
process dies with a position open, the protective SL-M order stays at the broker — but
nothing will square it off at 15:12. Check the Fyers app. Orders are rejected outright if
they arrive from an IP that is not the one whitelisted on the app, so the machine that runs
`live` must have that IP (see section 8). The live order path compiles and is unit-tested at
the payload level, but it has **not** been exercised against a funded account from this
repository: verify with one share first.

**No edge is claimed for the default parameters.** They are a documented, sensible starting
point. Whether this strategy has positive expectancy on your universe in this regime is an
empirical question you answer with the backtester and then paper trading. Expect it to need
work — the demo above is negative after costs, and that is an honest default rather than a
tuned-to-look-good one.

---

## 8. Indian regulatory notes

- **SEBI retail algo rules, in force since 1 April 2026.** They are not optional:
  - **A static IP is mandatory for order placement.** Register it on the app in the
    [API dashboard](https://fyers.in/web/api-dashboard/user-apps). Every order from any
    other IP is rejected with *“Orders are only allowed from whitelisted IP addresses”*.
    Home broadband and mobile hotspots rotate IPs daily, so a normal laptop does not work
    for `live` unless your ISP gives you a static IP; a small cloud VM with a fixed public
    IP (AWS/GCP/any VPS — Fyers explicitly allows these) is the practical answer. Data
    APIs (`fetch`, quotes, history) need no static IP, so backtesting anywhere is fine.
  - **One app, type 200.** Old `-100` apps are data-only since 1 Apr 2026 and cannot
    place orders. The new app ID ends in `-200`.
  - **Daily 2FA.** Log in and exchange an auth code every trading day; refresh-token
    sessions are not supported. Tokens do not survive the night.
  - **Market orders run under MPP** (Market Price Protection) and are capped at 10 orders
    per second. This repo's type-2 entries and type-3 SL-M stops are correct; both are
    executed as MPP.
  - Every order carries `orderTag: "fyers-intraday"` so you can identify algo orders.
  - Third-party platforms that place orders must be empanelled with the broker. Running
    your own code against your own account, as here, does not go through an empanelled
    platform.
- **MIS square-off.** Fyers force-squares intraday positions shortly after 15:15 with
  penalties and a brokerage charge. This system exits at 15:12; do not disable that.
- **Taxes.** Intraday equity gains are speculative business income, taxed at your slab.
  STT, stamp duty and GST are already modelled in `trading/costs.py`. Keep your contract
  notes; reconcile them against `state/trades_YYYYMMDD.csv`.
- **Account requirements.** Any Indian trading + DEMAT account with Fyers works; nothing
  here needs a US brokerage or margin account.

---

## 9. Architecture

```
trading/
  config.py       typed, validated config; env overrides; HH:MM parsing
  indicators.py   EMA, Wilder ATR, session VWAP, opening range (no lookahead)
  strategy.py     ORB + VWAP + trend + volume, long and short
  risk.py         sizing + daily loss/target/trade limits
  costs.py        Fyers intraday charges, STT, GST, stamp, slippage
  portfolio.py    positions, fills, per-trade and realised P&L
  backtest.py     event-driven engine + metrics
  fyers_api.py    auth-code flow, token cache, REST wrapper, orders
  data.py         history fetch/cache, CSV loader, synthetic data
  live.py         paper/live intraday loop, protective SL-M, trade journal
  cli.py          command line entry points
tests/            25 tests: indicators, costs, risk, backtest invariants
```

## 10. What would actually improve the odds

In rough order of impact: fewer, higher-quality trades (costs dominate); a volatility or
regime filter (this breakout dies in chop); testing on 1–2 years of real data across many
symbols rather than 6; measuring slippage from your own fills and feeding it back into the
model; then position sizing on realised edge rather than a hope. None of that changes the
arithmetic in section 1.

---

MIT licensed. **Not investment advice.** Markets can and will take your money; use only
capital you can afford to lose, and paper trade first.
