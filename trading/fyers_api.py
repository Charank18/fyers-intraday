"""Fyers API v3 wrapper: auth, data and order placement.

Uses the official ``fyers-apiv3`` SDK. Endpoint behaviour follows the published
v3 docs (``api-t1.fyers.in``):

* auth code -> access token via ``validate-authcode`` (SHA-256 app id hash)
* intraday orders use ``productType="INTRADAY"`` and order ``type`` 2 (market)
  / 3 (SL-M); bracket and cover orders are deprecated by Fyers and not used
* orders are rate limited to 10/second; this wrapper retries only on 429/5xx and
  never blindly re-sends a placement (check the order book instead)
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from .config import IST, FyersConfig


class FyersError(RuntimeError):
    """Raised when the Fyers API returns an error payload."""


TICK_SIZE = 0.05


def round_to_tick(price: float, tick: float = TICK_SIZE) -> float:
    return round(round(price / tick) * tick, 2)


@dataclass
class TokenBundle:
    access_token: str
    client_id: str
    created_at: str

    def as_dict(self) -> dict:
        return {
            "access_token": self.access_token,
            "client_id": self.client_id,
            "created_at": self.created_at,
        }


def _normalise_token(client_id: str, token: str) -> str:
    token = token.strip()
    if token and not token.startswith(f"{client_id}:"):
        return f"{client_id}:{token}"
    return token


class FyersAuth:
    def __init__(self, config: FyersConfig):
        if not config.is_configured:
            raise FyersError(
                "Fyers client_id / secret_key are missing. Set FYERS_CLIENT_ID and "
                "FYERS_SECRET_KEY (or fill config.yaml) and try again."
            )
        self.config = config

    # ------------------------------------------------------------------ #
    def login_url(self, state: str = "fyers-intraday") -> str:
        from fyers_apiv3 import fyersModel

        session = fyersModel.SessionModel(
            client_id=self.config.client_id,
            secret_key=self.config.secret_key,
            redirect_uri=self.config.redirect_uri,
            response_type="code",
            grant_type="authorization_code",
            state=state,
        )
        return session.generate_authcode()

    def exchange_code(self, auth_code: str) -> TokenBundle:
        """Swap the one-time ``auth_code`` from the redirect URL for a token."""
        from fyers_apiv3 import fyersModel

        session = fyersModel.SessionModel(
            client_id=self.config.client_id,
            secret_key=self.config.secret_key,
            redirect_uri=self.config.redirect_uri,
            response_type="code",
            grant_type="authorization_code",
        )
        session.set_token(auth_code.strip())
        response = session.generate_token()
        token = (response or {}).get("access_token")
        if not token:
            raise FyersError(f"token exchange failed: {response}")
        return TokenBundle(
            access_token=_normalise_token(self.config.client_id, token),
            client_id=self.config.client_id,
            created_at=dt.datetime.now(IST).isoformat(timespec="seconds"),
        )


# --------------------------------------------------------------------------- #
# token persistence
# --------------------------------------------------------------------------- #
def token_path(custom: Optional[str | Path] = None) -> Path:
    return Path(custom or os.environ.get("FYERS_TOKEN_FILE") or "state/token.json")


def save_token(bundle: TokenBundle, custom: Optional[str | Path] = None) -> Path:
    path = token_path(custom)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(bundle.as_dict(), indent=2), encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return path


def load_token(custom: Optional[str | Path] = None) -> Optional[TokenBundle]:
    path = token_path(custom)
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not payload.get("access_token"):
        return None
    return TokenBundle(
        access_token=payload["access_token"],
        client_id=payload.get("client_id", ""),
        created_at=payload.get("created_at", ""),
    )


# --------------------------------------------------------------------------- #
# client
# --------------------------------------------------------------------------- #
class FyersClient:
    def __init__(self, config: FyersConfig, token: Optional[str] = None):
        from fyers_apiv3 import fyersModel

        token = token or config.access_token or (load_token() or TokenBundle("", "", "")).access_token
        if not token:
            raise FyersError(
                "no Fyers access token. Run `python -m trading.cli auth` first, or set "
                "FYERS_ACCESS_TOKEN."
            )
        Path(config.log_path).parent.mkdir(parents=True, exist_ok=True)
        self.config = config
        self.model = fyersModel.FyersModel(
            client_id=config.client_id,
            is_async=False,
            token=_normalise_token(config.client_id, token),
            log_path=config.log_path,
        )

    # -- helpers -------------------------------------------------------- #
    @staticmethod
    def _unwrap(response: Any, what: str) -> Any:
        if not isinstance(response, dict):
            return response
        if response.get("s") == "error" or response.get("code") not in (None, 200, 1101, 1102):
            raise FyersError(f"{what} failed: {response}")
        return response

    def _retry(self, func, what: str, attempts: int = 3):
        last: Optional[Exception] = None
        for attempt in range(attempts):
            try:
                return self._unwrap(func(), what)
            except FyersError as exc:
                last = exc
                message = str(exc)
                if "429" not in message and "Too Many" not in message:
                    raise
                time.sleep(1.0 * (attempt + 1))
        raise last if last else FyersError(f"{what} failed")

    # -- data ----------------------------------------------------------- #
    def history(
        self, symbol: str, resolution: str, start: dt.datetime, end: dt.datetime
    ) -> List[list]:
        payload = {
            "symbol": symbol,
            "resolution": resolution,
            "date_format": "0",
            "range_from": str(int(start.timestamp())),
            "range_to": str(int(end.timestamp())),
            "cont_flag": "1",
        }
        response = self._retry(lambda: self.model.history(data=payload), f"history {symbol}")
        candles = (response or {}).get("candles") or []
        if response.get("s") == "error":
            raise FyersError(f"history {symbol} failed: {response}")
        return candles

    def quotes(self, symbols: Iterable[str]) -> Dict[str, dict]:
        symbol_list = ",".join(symbols)
        response = self._retry(lambda: self.model.quotes({"symbols": symbol_list}), "quotes")
        return {item.get("n", ""): item for item in (response or {}).get("d", []) or []}

    def funds(self) -> dict:
        return self._retry(self.model.funds, "funds")

    def positions(self) -> List[dict]:
        response = self._retry(self.model.positions, "positions")
        return (response or {}).get("netPositions", []) or []

    def orderbook(self) -> List[dict]:
        response = self._retry(lambda: self.model.orderbook(), "orderbook")
        return (response or {}).get("orderBook", []) or []

    # -- orders --------------------------------------------------------- #
    def place_market_order(self, symbol: str, qty: int, side: int) -> str:
        return self._place(symbol, qty, side, order_type=2, limit=0.0, stop=0.0)

    def place_limit_order(self, symbol: str, qty: int, side: int, price: float) -> str:
        return self._place(symbol, qty, side, order_type=1, limit=round_to_tick(price), stop=0.0)

    def place_stop_order(self, symbol: str, qty: int, side: int, trigger: float) -> str:
        """SL-M protective stop. ``side`` is the side of the *exit* order."""
        return self._place(symbol, qty, side, order_type=3, limit=0.0, stop=round_to_tick(trigger))

    def _place(
        self, symbol: str, qty: int, side: int, order_type: int, limit: float, stop: float
    ) -> str:
        if qty <= 0:
            raise FyersError("order quantity must be positive")
        payload = {
            "symbol": symbol,
            "qty": int(qty),
            "type": order_type,
            "side": int(side),
            "productType": "INTRADAY",
            "limitPrice": float(limit),
            "stopPrice": float(stop),
            "validity": "DAY",
            "disclosedQty": 0,
            "offlineOrder": False,
            "isSliceOrder": False,
            "orderTag": "fyers-intraday",
        }
        response = self._retry(lambda: self.model.place_order(data=payload), f"order {symbol}")
        order_id = (response or {}).get("id")
        if not order_id:
            raise FyersError(f"order placement returned no id: {response}")
        return str(order_id)

    def cancel_order(self, order_id: str) -> dict:
        return self._retry(lambda: self.model.cancel_order({"id": order_id}), "cancel")

    def exit_all(self) -> dict:
        return self._retry(lambda: self.model.exit_positions({}), "exit all positions")
