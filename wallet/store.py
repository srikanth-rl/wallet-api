"""Accounts, balances and the rules for moving money between them.

Amounts are always whole paise (int), never floats. Every balance change is
written in the same SQLite transaction as the ledger row that explains it, so
replaying the ledger always reproduces every balance (see ``Wallet.reconcile``).
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from typing import Any, Callable, Iterator

MAX_AMOUNT = 10**12  # 1,000 crore rupees in a single deposit or transfer
MAX_BALANCE = 10**15  # keeps every sum far below SQLite's 64-bit integer limit
MAX_NAME_LENGTH = 100
MAX_KEY_LENGTH = 255

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    balance     INTEGER NOT NULL DEFAULT 0 CHECK (balance >= 0),
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ledger (
    id               TEXT PRIMARY KEY,
    type             TEXT NOT NULL CHECK (type IN ('deposit', 'transfer')),
    from_account_id  TEXT REFERENCES accounts (id),
    to_account_id    TEXT NOT NULL REFERENCES accounts (id),
    amount           INTEGER NOT NULL CHECK (amount > 0),
    created_at       TEXT NOT NULL,
    -- deposits come from outside the system; transfers always have a source
    CHECK ((type = 'deposit') = (from_account_id IS NULL))
);
CREATE INDEX IF NOT EXISTS ledger_from_account ON ledger (from_account_id);
CREATE INDEX IF NOT EXISTS ledger_to_account ON ledger (to_account_id);

CREATE TABLE IF NOT EXISTS idempotency_keys (
    key          TEXT PRIMARY KEY,
    fingerprint  TEXT NOT NULL,
    result       TEXT NOT NULL,
    created_at   TEXT NOT NULL
);
"""


class WalletError(Exception):
    """A request the wallet refuses. ``code`` is stable and machine-readable."""

    code = "wallet_error"

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class InvalidRequest(WalletError):
    code = "invalid_request"


class AccountNotFound(WalletError):
    code = "account_not_found"


class InsufficientFunds(WalletError):
    code = "insufficient_funds"


class BalanceLimitExceeded(WalletError):
    code = "balance_limit_exceeded"


class IdempotencyKeyReused(WalletError):
    code = "idempotency_key_reused"


Result = tuple[dict[str, Any], bool]  # (resource, replayed from an earlier request)


class Wallet:
    def __init__(self, path: str) -> None:
        self.path = path
        with closing(self._connect()) as conn:
            # WAL lets reads run while a write is in progress, and survives restarts.
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(SCHEMA)

    # -- public operations -------------------------------------------------

    def create_account(self, name: Any, idempotency_key: str | None = None) -> Result:
        name = _check_name(name)

        def action(conn: sqlite3.Connection) -> dict[str, Any]:
            account = {"id": _new_id("acc"), "name": name, "balance": 0, "created_at": _now()}
            conn.execute(
                "INSERT INTO accounts (id, name, balance, created_at)"
                " VALUES (:id, :name, :balance, :created_at)",
                account,
            )
            return account

        return self._once(idempotency_key, "create_account", {"name": name}, action)

    def deposit(self, account_id: Any, amount: Any, idempotency_key: str | None = None) -> Result:
        account_id = _check_id(account_id, "account_id")
        amount = _check_amount(amount)

        def action(conn: sqlite3.Connection) -> dict[str, Any]:
            balance = _fetch_account(conn, account_id)["balance"]
            if balance + amount > MAX_BALANCE:
                raise BalanceLimitExceeded(f"account {account_id} cannot hold more than {MAX_BALANCE} paise")
            conn.execute("UPDATE accounts SET balance = balance + ? WHERE id = ?", (amount, account_id))
            return _record(conn, "deposit", None, account_id, amount)

        params = {"account_id": account_id, "amount": amount}
        return self._once(idempotency_key, "deposit", params, action)

    def transfer(
        self,
        from_account_id: Any,
        to_account_id: Any,
        amount: Any,
        idempotency_key: str | None = None,
    ) -> Result:
        source = _check_id(from_account_id, "from_account_id")
        target = _check_id(to_account_id, "to_account_id")
        amount = _check_amount(amount)
        if source == target:
            raise InvalidRequest("from_account_id and to_account_id must be different accounts")

        def action(conn: sqlite3.Connection) -> dict[str, Any]:
            source_balance = _fetch_account(conn, source)["balance"]
            target_balance = _fetch_account(conn, target)["balance"]
            if source_balance < amount:
                raise InsufficientFunds(
                    f"account {source} has {source_balance} paise and cannot send {amount}"
                )
            if target_balance + amount > MAX_BALANCE:
                raise BalanceLimitExceeded(f"account {target} cannot hold more than {MAX_BALANCE} paise")
            conn.execute("UPDATE accounts SET balance = balance - ? WHERE id = ?", (amount, source))
            conn.execute("UPDATE accounts SET balance = balance + ? WHERE id = ?", (amount, target))
            return _record(conn, "transfer", source, target, amount)

        params = {"from": source, "to": target, "amount": amount}
        return self._once(idempotency_key, "transfer", params, action)

    def get_account(self, account_id: Any) -> dict[str, Any]:
        account_id = _check_id(account_id, "account_id")
        with self._transaction(write=False) as conn:
            return _fetch_account(conn, account_id)

    def transactions(self, account_id: Any) -> list[dict[str, Any]]:
        """Every deposit and transfer touching the account, oldest first."""
        account_id = _check_id(account_id, "account_id")
        with self._transaction(write=False) as conn:
            _fetch_account(conn, account_id)
            rows = conn.execute(
                "SELECT id, type, from_account_id, to_account_id, amount, created_at FROM ledger"
                " WHERE from_account_id = ? OR to_account_id = ? ORDER BY rowid",
                (account_id, account_id),
            ).fetchall()
        return [dict(row) for row in rows]

    def reconcile(self) -> list[dict[str, Any]]:
        """Accounts whose stored balance disagrees with their ledger. Always empty if all is well."""
        with self._transaction(write=False) as conn:
            rows = conn.execute(
                """
                SELECT id, balance, ledger_balance FROM (
                    SELECT a.id, a.balance,
                           COALESCE((SELECT SUM(amount) FROM ledger WHERE to_account_id = a.id), 0)
                         - COALESCE((SELECT SUM(amount) FROM ledger WHERE from_account_id = a.id), 0)
                           AS ledger_balance
                    FROM accounts a
                ) WHERE balance != ledger_balance
                """
            ).fetchall()
        return [dict(row) for row in rows]

    # -- plumbing ----------------------------------------------------------

    def _connect(self) -> sqlite3.Connection:
        # A short-lived connection per operation means threads never share one.
        # isolation_level=None turns off the sqlite3 module's implicit BEGINs
        # so transaction boundaries are exactly the ones written below.
        conn = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    @contextmanager
    def _transaction(self, write: bool) -> Iterator[sqlite3.Connection]:
        with closing(self._connect()) as conn:
            # BEGIN IMMEDIATE takes the write lock before anything is read, so a
            # balance checked inside the transaction cannot change before it is
            # updated. Concurrent writers wait (up to `timeout`) for their turn.
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            try:
                yield conn
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")

    def _once(
        self,
        key: Any,
        operation: str,
        params: dict[str, Any],
        action: Callable[[sqlite3.Connection], dict[str, Any]],
    ) -> Result:
        """Run ``action`` in a write transaction, at most once per idempotency key.

        The key is stored in the same transaction as the money movement, so either
        both are committed or neither is. Refused requests are not stored: they had
        no effect, so retrying them with the same key is safe. Reusing a key for a
        different request is an error rather than a silent replay.
        """
        key = _check_key(key)
        fingerprint = hashlib.sha256(json.dumps([operation, params], sort_keys=True).encode()).hexdigest()
        with self._transaction(write=True) as conn:
            if key is not None:
                row = conn.execute(
                    "SELECT fingerprint, result FROM idempotency_keys WHERE key = ?", (key,)
                ).fetchone()
                if row is not None:
                    if row["fingerprint"] != fingerprint:
                        raise IdempotencyKeyReused("this Idempotency-Key was already used for a different request")
                    return json.loads(row["result"]), True
            result = action(conn)
            if key is not None:
                conn.execute(
                    "INSERT INTO idempotency_keys (key, fingerprint, result, created_at) VALUES (?, ?, ?, ?)",
                    (key, fingerprint, json.dumps(result), _now()),
                )
            return result, False


def _fetch_account(conn: sqlite3.Connection, account_id: str) -> dict[str, Any]:
    row = conn.execute(
        "SELECT id, name, balance, created_at FROM accounts WHERE id = ?", (account_id,)
    ).fetchone()
    if row is None:
        raise AccountNotFound(f"account {account_id} does not exist")
    return dict(row)


def _record(conn: sqlite3.Connection, type_: str, source: str | None, target: str, amount: int) -> dict[str, Any]:
    entry = {
        "id": _new_id("txn"),
        "type": type_,
        "from_account_id": source,
        "to_account_id": target,
        "amount": amount,
        "created_at": _now(),
    }
    conn.execute(
        "INSERT INTO ledger (id, type, from_account_id, to_account_id, amount, created_at)"
        " VALUES (:id, :type, :from_account_id, :to_account_id, :amount, :created_at)",
        entry,
    )
    return entry


def _check_amount(value: Any) -> int:
    # bool is a subclass of int, so `true` would otherwise be accepted as 1 paisa.
    if isinstance(value, bool) or not isinstance(value, int):
        raise InvalidRequest("amount must be a whole number of paise, e.g. 2500 for 25 rupees")
    if value <= 0:
        raise InvalidRequest("amount must be greater than zero")
    if value > MAX_AMOUNT:
        raise InvalidRequest(f"amount cannot be more than {MAX_AMOUNT} paise")
    return value


def _check_id(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value:
        raise InvalidRequest(f"{field} is required and must be a string")
    return value


def _check_name(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise InvalidRequest("name is required and must be a non-empty string")
    value = value.strip()
    if len(value) > MAX_NAME_LENGTH:
        raise InvalidRequest(f"name cannot be longer than {MAX_NAME_LENGTH} characters")
    return value


def _check_key(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not 0 < len(value) <= MAX_KEY_LENGTH:
        raise InvalidRequest(f"Idempotency-Key must be between 1 and {MAX_KEY_LENGTH} characters")
    return value


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex}"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
