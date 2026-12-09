"""Minimal, dependency-light client for the Kalshi Trade API v2.

Authentication: every private request carries three headers

    KALSHI-ACCESS-KEY        the API key id
    KALSHI-ACCESS-TIMESTAMP  unix time in milliseconds
    KALSHI-ACCESS-SIGNATURE  base64(RSA-PSS-SHA256(timestamp + METHOD + path))

where ``path`` is the URL path *including* ``/trade-api/v2`` and *excluding*
the query string.
"""
from __future__ import annotations

import base64
import logging
import random
import threading
import time
import uuid
from typing import Any, Iterator
from urllib.parse import urlparse

import requests
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

log = logging.getLogger(__name__)

BASE_URLS = {
    "prod": "https://api.elections.kalshi.com/trade-api/v2",
    "demo": "https://demo-api.kalshi.co/trade-api/v2",
}

RETRY_STATUSES = {429, 500, 502, 503, 504}


class KalshiError(RuntimeError):
    def __init__(self, status: int, message: str, body: Any = None):
        super().__init__(f"HTTP {status}: {message}")
        self.status = status
        self.body = body


def load_private_key(path: str | None = None, pem: str | None = None) -> rsa.RSAPrivateKey:
    if pem is None:
        if not path:
            raise ValueError("no private key given (KALSHI_PRIVATE_KEY_PATH or KALSHI_PRIVATE_KEY)")
        with open(path, "rb") as fh:
            data = fh.read()
    else:
        # Allow keys passed through env vars with literal "\n".
        data = pem.replace("\\n", "\n").encode()
    key = serialization.load_pem_private_key(data, password=None)
    if not isinstance(key, rsa.RSAPrivateKey):
        raise ValueError("Kalshi keys are RSA keys")
    return key


def sign_request(private_key: rsa.RSAPrivateKey, timestamp_ms: int, method: str, path: str) -> str:
    message = f"{timestamp_ms}{method.upper()}{path}".encode()
    signature = private_key.sign(
        message,
        padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH),
        hashes.SHA256(),
    )
    return base64.b64encode(signature).decode()


class KalshiClient:
    def __init__(
        self,
        base_url: str,
        key_id: str | None = None,
        private_key: rsa.RSAPrivateKey | None = None,
        *,
        session: requests.Session | None = None,
        timeout: float = 15.0,
        min_interval: float = 0.15,  # stay well under the basic-tier rate limit
        max_retries: int = 5,
    ):
        self.base_url = base_url.rstrip("/")
        self.base_path = urlparse(self.base_url).path
        self.key_id = key_id
        self.private_key = private_key
        self.session = session or requests.Session()
        self.session.headers.update({"Accept": "application/json", "User-Agent": "kalshi-bot/1.0"})
        self.timeout = timeout
        self.min_interval = min_interval
        self.max_retries = max_retries
        self._lock = threading.Lock()
        self._last_call = 0.0
        self.cancel = threading.Event()  # set by the bot on shutdown: abandon retries at once

    @property
    def authenticated(self) -> bool:
        return bool(self.key_id and self.private_key)

    # ------------------------------------------------------------------ core
    def _throttle(self) -> None:
        with self._lock:
            wait = self._last_call + self.min_interval - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last_call = time.monotonic()

    def _auth_headers(self, method: str, endpoint: str) -> dict[str, str]:
        if not self.authenticated:
            raise KalshiError(401, "this call needs KALSHI_API_KEY_ID and a private key")
        ts = int(time.time() * 1000)
        path = self.base_path + endpoint.split("?")[0]
        return {
            "KALSHI-ACCESS-KEY": self.key_id,
            "KALSHI-ACCESS-TIMESTAMP": str(ts),
            "KALSHI-ACCESS-SIGNATURE": sign_request(self.private_key, ts, method, path),
        }

    def request(self, method: str, endpoint: str, *, params: dict | None = None,
                json: dict | None = None, auth: bool = False) -> dict:
        params = {k: v for k, v in (params or {}).items() if v is not None}
        url = self.base_url + endpoint
        for attempt in range(self.max_retries + 1):
            if self.cancel.is_set():
                raise KalshiError(0, "cancelled: bot is stopping")
            self._throttle()
            headers = self._auth_headers(method, endpoint) if (auth or self.authenticated) else {}
            try:
                resp = self.session.request(method, url, params=params, json=json,
                                            headers=headers, timeout=self.timeout)
            except requests.RequestException as exc:
                if attempt >= self.max_retries:
                    raise KalshiError(0, f"network error: {exc}") from exc
                self._backoff(attempt, f"network error {exc}")
                continue
            if resp.status_code in RETRY_STATUSES and attempt < self.max_retries:
                self._backoff(attempt, f"HTTP {resp.status_code}", resp.headers.get("Retry-After"))
                continue
            if resp.status_code >= 400:
                try:
                    body = resp.json()
                except ValueError:
                    body = resp.text
                msg = body.get("error", body) if isinstance(body, dict) else body
                raise KalshiError(resp.status_code, str(msg)[:500], body)
            if not resp.content:
                return {}
            return resp.json()
        raise KalshiError(0, "retries exhausted")  # pragma: no cover

    def _backoff(self, attempt: int, why: str, retry_after: str | None = None) -> None:
        delay = min(30.0, (2 ** attempt) * 0.5 + random.random() * 0.5)
        if retry_after:
            try:
                delay = max(delay, float(retry_after))
            except ValueError:
                pass
        log.warning("Kalshi request failed (%s); retrying in %.1fs", why[:200], delay)
        self.cancel.wait(delay)

    # --------------------------------------------------------------- market
    def exchange_status(self) -> dict:
        return self.request("GET", "/exchange/status")

    def get_markets(self, **params) -> dict:
        return self.request("GET", "/markets", params=params)

    def iter_markets(self, page_size: int = 200, max_pages: int = 50, **params) -> Iterator[dict]:
        cursor = None
        for _ in range(max_pages):
            data = self.get_markets(limit=page_size, cursor=cursor, **params)
            yield from data.get("markets") or []
            cursor = data.get("cursor")
            if not cursor:
                return

    def get_market(self, ticker: str) -> dict:
        return self.request("GET", f"/markets/{ticker}").get("market", {})

    def get_orderbook(self, ticker: str, depth: int = 10) -> dict:
        return self.request("GET", f"/markets/{ticker}/orderbook", params={"depth": depth})

    # ------------------------------------------------------------ portfolio
    def get_balance(self) -> dict:
        return self.request("GET", "/portfolio/balance", auth=True)

    def get_positions(self, **params) -> dict:
        return self.request("GET", "/portfolio/positions", params=params, auth=True)

    def get_orders(self, **params) -> dict:
        return self.request("GET", "/portfolio/orders", params=params, auth=True)

    def get_order(self, order_id: str) -> dict:
        return self.request("GET", f"/portfolio/orders/{order_id}", auth=True).get("order", {})

    def get_fills(self, **params) -> dict:
        return self.request("GET", "/portfolio/fills", params=params, auth=True)

    def create_order(self, *, ticker: str, side: str, action: str, count: int, price_cents: int,
                     time_in_force: str | None = "immediate_or_cancel",
                     client_order_id: str | None = None) -> dict:
        if side not in ("yes", "no") or action not in ("buy", "sell"):
            raise ValueError("side must be yes/no and action buy/sell")
        if not 1 <= price_cents <= 99 or count < 1:
            raise ValueError("price must be 1..99 cents and count >= 1")
        body: dict[str, Any] = {
            "ticker": ticker,
            "client_order_id": client_order_id or str(uuid.uuid4()),
            "side": side,
            "action": action,
            "count": int(count),
            "type": "limit",
            f"{side}_price": int(price_cents),
        }
        if time_in_force:
            body["time_in_force"] = time_in_force
        return self.request("POST", "/portfolio/orders", json=body, auth=True).get("order", {})

    def cancel_order(self, order_id: str) -> dict:
        return self.request("DELETE", f"/portfolio/orders/{order_id}", auth=True)
