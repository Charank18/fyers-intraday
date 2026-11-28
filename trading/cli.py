"""Command line interface.

    python -m trading.cli auth                 # one-time daily Fyers login
    python -m trading.cli fetch --days 90      # cache candles for the universe
    python -m trading.cli backtest --demo      # exercise the engine, no token
    python -m trading.cli backtest --days 120  # real data, cached
    python -m trading.cli paper                # live data, simulated fills
    python -m trading.cli live --yes           # real orders (dangerous)
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path

from . import __version__
from .backtest import run_backtest
from .config import IST, AppConfig, load_config
from .data import load_range, read_csv_dir, synthetic_candles
from .fyers_api import (
    FyersAuth,
    FyersClient,
    FyersError,
    load_token,
    save_token,
)

BANNER = (
    "fyers-intraday {v} - intraday NSE system for Fyers.\n"
    "Trading involves risk of loss. No return is guaranteed; backtests are not forecasts.\n"
).format(v=__version__)


def _symbols(args, config: AppConfig):
    return args.symbols.split(",") if getattr(args, "symbols", None) else list(config.universe)


def cmd_auth(args, config: AppConfig) -> int:
    auth = FyersAuth(config.fyers)
    print("\n1) Open this URL in a browser and log in to Fyers:\n")
    print(auth.login_url())
    print(
        "\n2) After login you are redirected to your redirect URI. The URL contains"
        "\n   ?auth_code=...&state=...  Copy the auth_code value.\n"
    )
    code = input("Paste auth_code: ").strip()
    if not code:
        print("no auth code provided", file=sys.stderr)
        return 1
    bundle = auth.exchange_code(code)
    path = save_token(bundle)
    print(f"\ntoken saved to {path} (valid for the trading day)")
    return 0


def cmd_fetch(args, config: AppConfig) -> int:
    client = FyersClient(config.fyers)
    end = args.to or dt.date.today()
    start = args.since or (end - dt.timedelta(days=args.days))
    frames = load_range(
        config,
        client,
        _symbols(args, config),
        str(config.strategy.candle_minutes),
        start,
        end,
        use_cache=False,
    )
    for symbol, frame in frames.items():
        print(f"{symbol:22s} {len(frame):7d} candles  {frame.index.min() if len(frame) else '-'} -> "
              f"{frame.index.max() if len(frame) else '-'}")
    return 0


def _load_data(args, config: AppConfig):
    if args.demo:
        print("using SYNTHETIC random-walk candles - results are meaningless for real trading\n")
        return synthetic_candles(symbols=_symbols(args, config), days=args.days)
    if args.csv:
        return read_csv_dir(args.csv, str(config.strategy.candle_minutes))
    client = FyersClient(config.fyers)
    end = args.to or dt.date.today()
    start = args.since or (end - dt.timedelta(days=args.days))
    return load_range(config, client, _symbols(args, config),
                      str(config.strategy.candle_minutes), start, end)


def cmd_backtest(args, config: AppConfig) -> int:
    data = _load_data(args, config)
    if not data:
        print("no data loaded", file=sys.stderr)
        return 1
    result = run_backtest(config, data, starting_capital=args.capital or config.capital)
    print(result.summary())

    if result.symbol_stats:
        print("\nper symbol")
        for symbol, row in sorted(result.symbol_stats.items()):
            print(f"  {symbol:22s} trades={row['trades']:3d} win%={row['win_rate_pct']:5.1f} "
                  f"net={row['net']:>10,.2f}")

    if result.trades:
        print("\nlast 10 trades")
        for trade in result.trades[-10:]:
            print(f"  {trade.symbol:20s} {'LONG' if trade.side > 0 else 'SHORT':5s} "
                  f"{trade.qty:5d} {trade.entry_price:9.2f}->{trade.exit_price:9.2f} "
                  f"{trade.reason:10s} net {trade.net:>9,.2f} {trade.r_multiple:+.2f}R")

    out_dir = Path("state")
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now(IST).strftime("%Y%m%d_%H%M%S")
    payload = {
        "generated_at": dt.datetime.now(IST).isoformat(timespec="seconds"),
        "mode": "demo" if args.demo else "data",
        "metrics": result.metrics,
        "trades": result.to_rows(),
    }
    (out_dir / f"backtest_{stamp}.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")
    result.daily_equity.to_csv(out_dir / f"equity_{stamp}.csv")
    print(f"\nsaved state/backtest_{stamp}.json and state/equity_{stamp}.csv")
    return 0


def cmd_paper(args, config: AppConfig) -> int:
    from .live import LiveTrader

    client = FyersClient(config.fyers)
    trader = LiveTrader(config, client=client, live=False)
    trader.run(_symbols(args, config))
    return 0


def cmd_live(args, config: AppConfig) -> int:
    from .live import LiveTrader

    if not args.yes:
        print(
            "refusing to place real orders without --yes.\n"
            "Run `paper` mode first and read the README risk section.",
            file=sys.stderr,
        )
        return 2
    print(
        "LIVE MODE: real money will be traded. Ctrl-C stops new entries; "
        "open positions must be closed from the Fyers app if the process dies.\n"
    )
    client = FyersClient(config.fyers)
    trader = LiveTrader(config, client=client, live=True)
    trader.run(_symbols(args, config))
    return 0


def cmd_status(args, config: AppConfig) -> int:
    token = load_token()
    print(f"config: capital={config.capital:,.2f} mode={config.mode} "
          f"symbols={len(config.universe)}")
    print(f"universe: {', '.join(config.universe)}")
    print(f"strategy: ORB {config.strategy.opening_range_minutes}m + VWAP, "
          f"{config.strategy.candle_minutes}m candles, {config.strategy.target_r_multiple}R target")
    print(f"risk: {config.risk.risk_per_trade_pct}%/trade, "
          f"daily stop {config.risk.daily_loss_limit_pct}%, "
          f"daily target {config.risk.daily_profit_target_pct}%")
    print(f"token: {'found (' + token.created_at + ')' if token else 'MISSING - run `auth`'}")
    print(f"fyers app: {'configured' if config.fyers.is_configured else 'MISSING credentials'}")
    return 0 if token else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="fyers-intraday", description=BANNER)
    parser.add_argument("--config", help="path to config.yaml", default=None)
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("auth", help="exchange a Fyers auth code for an access token").set_defaults(func=cmd_auth)
    sub.add_parser("status", help="show config and token status").set_defaults(func=cmd_status)

    fetch = sub.add_parser("fetch", help="download and cache candles")
    fetch.add_argument("--days", type=int, default=90)
    fetch.add_argument("--since", type=dt.date.fromisoformat)
    fetch.add_argument("--to", type=dt.date.fromisoformat)
    fetch.add_argument("--symbols")
    fetch.set_defaults(func=cmd_fetch)

    back = sub.add_parser("backtest", help="run a historical simulation")
    back.add_argument("--days", type=int, default=120)
    back.add_argument("--since", type=dt.date.fromisoformat)
    back.add_argument("--to", type=dt.date.fromisoformat)
    back.add_argument("--csv", help="directory of SYMBOL.csv candles instead of Fyers")
    back.add_argument("--demo", action="store_true", help="synthetic data, no credentials")
    back.add_argument("--capital", type=float)
    back.add_argument("--symbols")
    back.set_defaults(func=cmd_backtest)

    paper = sub.add_parser("paper", help="live data, simulated fills")
    paper.add_argument("--symbols")
    paper.set_defaults(func=cmd_paper)

    live = sub.add_parser("live", help="place real orders (requires --yes)")
    live.add_argument("--symbols")
    live.add_argument("--yes", action="store_true")
    live.set_defaults(func=cmd_live)
    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    print(BANNER)
    try:
        config = load_config(args.config)
    except (ValueError, OSError) as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 1
    try:
        return args.func(args, config)
    except FyersError as exc:
        print(f"fyers error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\ninterrupted")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
