"""HTTP layer: routes JSON requests to the Wallet and maps its errors to status codes."""

from __future__ import annotations

import json
import re
import sys
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import unquote, urlsplit

from .store import (
    AccountNotFound,
    BalanceLimitExceeded,
    IdempotencyKeyReused,
    InsufficientFunds,
    InvalidRequest,
    Wallet,
    WalletError,
)

MAX_BODY_BYTES = 64 * 1024


class PayloadTooLarge(WalletError):
    code = "payload_too_large"


ERROR_STATUS = {
    InvalidRequest: 400,
    AccountNotFound: 404,
    InsufficientFunds: 409,
    BalanceLimitExceeded: 409,
    PayloadTooLarge: 413,
    IdempotencyKeyReused: 422,
}

ROUTES = [
    (method, re.compile(pattern), name)
    for method, pattern, name in [
        ("GET", r"/", "index"),
        ("GET", r"/health", "health"),
        ("POST", r"/accounts", "create_account"),
        ("GET", r"/accounts/(?P<account_id>[^/]+)", "get_account"),
        ("POST", r"/accounts/(?P<account_id>[^/]+)/deposits", "deposit"),
        ("GET", r"/accounts/(?P<account_id>[^/]+)/transactions", "transactions"),
        ("POST", r"/transfers", "transfer"),
    ]
]

Response = tuple[int, Any, dict[str, str]]


class WalletServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 128

    def __init__(self, address: tuple[str, int], wallet: Wallet, quiet: bool = False) -> None:
        self.wallet = wallet
        self.quiet = quiet
        super().__init__(address, WalletHandler)


def make_server(wallet: Wallet, host: str = "127.0.0.1", port: int = 8000, quiet: bool = False) -> WalletServer:
    return WalletServer((host, port), wallet, quiet=quiet)


class WalletHandler(BaseHTTPRequestHandler):
    server: WalletServer
    server_version = "wallet-api/1.0"

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")

    # -- endpoints ---------------------------------------------------------

    def handle_index(self) -> Response:
        return 200, {
            "service": "wallet-api",
            "amounts": "integers in paise (2500 = 25 rupees)",
            "endpoints": [
                "POST /accounts {name}",
                "GET /accounts/{id}",
                "POST /accounts/{id}/deposits {amount}",
                "POST /transfers {from_account_id, to_account_id, amount}",
                "GET /accounts/{id}/transactions",
                "GET /health",
            ],
            "idempotency": "send an Idempotency-Key header on any POST",
        }, {}

    def handle_health(self) -> Response:
        return 200, {"status": "ok"}, {}

    def handle_create_account(self) -> Response:
        body = self._read_json()
        account, replayed = self.server.wallet.create_account(
            body.get("name"), idempotency_key=self._idempotency_key()
        )
        return 201, account, _replay_headers(replayed)

    def handle_get_account(self, account_id: str) -> Response:
        return 200, self.server.wallet.get_account(account_id), {}

    def handle_deposit(self, account_id: str) -> Response:
        body = self._read_json()
        entry, replayed = self.server.wallet.deposit(
            account_id, body.get("amount"), idempotency_key=self._idempotency_key()
        )
        return 201, entry, _replay_headers(replayed)

    def handle_transactions(self, account_id: str) -> Response:
        return 200, {"transactions": self.server.wallet.transactions(account_id)}, {}

    def handle_transfer(self) -> Response:
        body = self._read_json()
        entry, replayed = self.server.wallet.transfer(
            body.get("from_account_id"),
            body.get("to_account_id"),
            body.get("amount"),
            idempotency_key=self._idempotency_key(),
        )
        return 201, entry, _replay_headers(replayed)

    # -- plumbing ----------------------------------------------------------

    def _dispatch(self, method: str) -> None:
        path = urlsplit(self.path).path
        allowed = []
        for route_method, pattern, name in ROUTES:
            match = pattern.fullmatch(path)
            if match is None:
                continue
            if route_method != method:
                allowed.append(route_method)
                continue
            params = {key: unquote(value) for key, value in match.groupdict().items()}
            try:
                status, body, headers = getattr(self, f"handle_{name}")(**params)
            except WalletError as error:
                status, body, headers = ERROR_STATUS.get(type(error), 400), _error(error.code, error.message), {}
            except Exception:
                traceback.print_exc(file=sys.stderr)
                status, body, headers = 500, _error("internal_error", "unexpected server error"), {}
            self._send(status, body, headers)
            return

        if allowed:
            message = f"{method} is not supported on {path}; use {', '.join(allowed)}"
            self._send(405, _error("method_not_allowed", message), {"Allow": ", ".join(allowed)})
        else:
            self._send(404, _error("not_found", f"no route for {method} {path}"), {})

    def _read_json(self) -> dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise InvalidRequest("Content-Length header must be a number") from None
        if length < 0:
            raise InvalidRequest("Content-Length header must not be negative")
        if length > MAX_BODY_BYTES:
            raise PayloadTooLarge(f"request body cannot be larger than {MAX_BODY_BYTES} bytes")
        raw = self.rfile.read(length) if length else b""
        if not raw.strip():
            return {}
        try:
            data = json.loads(raw)
        except (ValueError, RecursionError):
            raise InvalidRequest("request body must be valid JSON") from None
        if not isinstance(data, dict):
            raise InvalidRequest("request body must be a JSON object")
        return data

    def _idempotency_key(self) -> str | None:
        return self.headers.get("Idempotency-Key")

    def _send(self, status: int, body: Any, headers: dict[str, str]) -> None:
        payload = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args: Any) -> None:
        if not self.server.quiet:
            super().log_message(format, *args)


def _error(code: str, message: str) -> dict[str, Any]:
    return {"error": {"code": code, "message": message}}


def _replay_headers(replayed: bool) -> dict[str, str]:
    return {"Idempotent-Replayed": "true"} if replayed else {}
