from __future__ import annotations

import json
import os
import shutil
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from typing import Any

from wallet.server import make_server
from wallet.store import Wallet

# Talk to the test server directly, even if http_proxy is set in the environment.
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class WalletTestCase(unittest.TestCase):
    """Gives each test a fresh wallet backed by its own SQLite file."""

    def setUp(self) -> None:
        tmp = tempfile.mkdtemp(prefix="wallet-test-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        self.db_path = os.path.join(tmp, "wallet.db")
        self.wallet = Wallet(self.db_path)

    def open_account(self, balance: int = 0, name: str = "test") -> str:
        account, _ = self.wallet.create_account(name)
        if balance:
            self.wallet.deposit(account["id"], balance)
        return account["id"]

    def balance(self, account_id: str) -> int:
        return self.wallet.get_account(account_id)["balance"]


class ServerTestCase(WalletTestCase):
    """Also runs the real HTTP server on a free port for the duration of each test."""

    def setUp(self) -> None:
        super().setUp()
        self.server = make_server(self.wallet, "127.0.0.1", 0, quiet=True)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def request(
        self,
        method: str,
        path: str,
        body: Any = None,
        headers: dict[str, str] | None = None,
        raw: bytes | None = None,
    ) -> tuple[int, Any, Any]:
        data = raw if raw is not None else (None if body is None else json.dumps(body).encode())
        req = urllib.request.Request(
            self.base_url + path,
            data=data,
            method=method,
            headers={"Content-Type": "application/json", **(headers or {})},
        )
        try:
            with _opener.open(req, timeout=60) as resp:
                return resp.status, json.loads(resp.read()), resp.headers
        except urllib.error.HTTPError as err:
            with err:
                return err.code, json.loads(err.read()), err.headers
