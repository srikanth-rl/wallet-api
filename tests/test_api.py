"""The HTTP API end to end, including transfers racing each other."""

from __future__ import annotations

import random
import threading
from concurrent.futures import ThreadPoolExecutor

from .support import ServerTestCase


class ApiTests(ServerTestCase):
    def create(self, name: str = "test", deposit: int = 0) -> str:
        status, account, _ = self.request("POST", "/accounts", {"name": name})
        self.assertEqual(status, 201)
        if deposit:
            status, _, _ = self.request("POST", f"/accounts/{account['id']}/deposits", {"amount": deposit})
            self.assertEqual(status, 201)
        return account["id"]

    def get_balance(self, account_id: str) -> int:
        status, account, _ = self.request("GET", f"/accounts/{account_id}")
        self.assertEqual(status, 200)
        return account["balance"]

    def test_create_deposit_transfer_and_read_balance(self) -> None:
        alice = self.create("Alice", deposit=10_000)
        bob = self.create("Bob")

        status, entry, _ = self.request(
            "POST", "/transfers", {"from_account_id": alice, "to_account_id": bob, "amount": 4_000}
        )

        self.assertEqual(status, 201)
        self.assertEqual(entry["amount"], 4_000)
        self.assertEqual(self.get_balance(alice), 6_000)
        self.assertEqual(self.get_balance(bob), 4_000)
        status, body, _ = self.request("GET", f"/accounts/{bob}/transactions")
        self.assertEqual(status, 200)
        self.assertEqual([t["id"] for t in body["transactions"]], [entry["id"]])

    def test_overdrawing_transfer_is_refused_with_409(self) -> None:
        alice = self.create(deposit=1_000)
        bob = self.create()

        status, body, _ = self.request(
            "POST", "/transfers", {"from_account_id": alice, "to_account_id": bob, "amount": 5_000}
        )

        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "insufficient_funds")
        self.assertEqual(self.get_balance(alice), 1_000)
        self.assertEqual(self.get_balance(bob), 0)

    def test_bad_input_gets_a_400_with_a_reason(self) -> None:
        alice = self.create(deposit=1_000)
        bob = self.create()
        cases = {
            "not json": b"{amount: 5}",
            "not an object": b"[1, 2]",
            "float amount": b'{"amount": 10.5}',
            "string amount": b'{"amount": "10"}',
            "missing amount": b"{}",
        }
        for label, raw in cases.items():
            with self.subTest(label):
                status, body, _ = self.request("POST", f"/accounts/{alice}/deposits", raw=raw)
                self.assertEqual(status, 400)
                self.assertEqual(body["error"]["code"], "invalid_request")

        status, _, _ = self.request("POST", "/transfers", {"from_account_id": alice, "amount": 10})
        self.assertEqual(status, 400)
        status, _, _ = self.request("POST", "/transfers", {"from_account_id": alice, "to_account_id": alice, "amount": 10})
        self.assertEqual(status, 400)
        self.assertEqual(self.get_balance(alice), 1_000)
        self.assertEqual(self.get_balance(bob), 0)

    def test_root_describes_the_api(self) -> None:
        status, body, _ = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("POST /transfers {from_account_id, to_account_id, amount}", body["endpoints"])

    def test_unknown_accounts_routes_and_methods(self) -> None:
        self.assertEqual(self.request("GET", "/accounts/acc_missing")[0], 404)
        self.assertEqual(self.request("POST", "/accounts/acc_missing/deposits", {"amount": 1})[0], 404)
        self.assertEqual(self.request("GET", "/nope")[0], 404)
        status, _, headers = self.request("GET", "/transfers")
        self.assertEqual(status, 405)
        self.assertEqual(headers["Allow"], "POST")

    def test_oversized_body_is_rejected(self) -> None:
        status, body, _ = self.request("POST", "/accounts", raw=b" " * (65 * 1024))
        self.assertEqual(status, 413)

    def test_idempotency_key_header_replays_the_first_response(self) -> None:
        alice = self.create(deposit=1_000)
        bob = self.create()
        payload = {"from_account_id": alice, "to_account_id": bob, "amount": 100}
        key = {"Idempotency-Key": "order-42"}

        first = self.request("POST", "/transfers", payload, headers=key)
        second = self.request("POST", "/transfers", payload, headers=key)
        different = self.request("POST", "/transfers", {**payload, "amount": 200}, headers=key)

        self.assertEqual((first[0], second[0]), (201, 201))
        self.assertEqual(first[1], second[1])
        self.assertIsNone(first[2]["Idempotent-Replayed"])
        self.assertEqual(second[2]["Idempotent-Replayed"], "true")
        self.assertEqual(different[0], 422)
        self.assertEqual(self.get_balance(bob), 100)


class ConcurrencyTests(ServerTestCase):
    """Fire many requests at once over real HTTP connections and check the books."""

    def run_together(self, jobs: list, workers: int) -> list:
        start = threading.Barrier(min(workers, len(jobs)))

        def run(job):
            try:
                start.wait(timeout=10)
            except threading.BrokenBarrierError:
                pass
            return job()

        with ThreadPoolExecutor(max_workers=workers) as pool:
            return list(pool.map(run, jobs))

    def test_racing_withdrawals_cannot_overdraw(self) -> None:
        source = self.open_account(1_000)
        target = self.open_account()
        payload = {"from_account_id": source, "to_account_id": target, "amount": 100}

        statuses = self.run_together(
            [lambda: self.request("POST", "/transfers", payload)[0] for _ in range(50)], workers=50
        )

        self.assertEqual(statuses.count(201), 10)
        self.assertEqual(statuses.count(409), 40)
        self.assertEqual(self.balance(source), 0)
        self.assertEqual(self.balance(target), 1_000)

    def test_concurrent_random_transfers_neither_create_nor_destroy_money(self) -> None:
        accounts = [self.open_account(10_000) for _ in range(10)]
        total_before = sum(self.balance(a) for a in accounts)
        rng = random.Random(7)

        def transfer_job():
            source, target = rng.sample(accounts, 2)
            amount = rng.randint(1, 4_000)
            payload = {"from_account_id": source, "to_account_id": target, "amount": amount}
            return lambda: self.request("POST", "/transfers", payload)[0]

        statuses = self.run_together([transfer_job() for _ in range(400)], workers=16)

        self.assertTrue(set(statuses) <= {201, 409}, set(statuses))
        balances = [self.balance(a) for a in accounts]
        self.assertEqual(sum(balances), total_before)
        self.assertTrue(all(b >= 0 for b in balances), balances)
        self.assertEqual(self.wallet.reconcile(), [])
        transfers = {t["id"] for a in accounts for t in self.wallet.transactions(a) if t["type"] == "transfer"}
        self.assertEqual(len(transfers), statuses.count(201))

    def test_concurrent_retries_with_one_key_move_money_once(self) -> None:
        source = self.open_account(1_000)
        target = self.open_account()
        payload = {"from_account_id": source, "to_account_id": target, "amount": 250}

        responses = self.run_together(
            [lambda: self.request("POST", "/transfers", payload, headers={"Idempotency-Key": "retry-me"})
             for _ in range(20)],
            workers=20,
        )

        self.assertEqual({status for status, _, _ in responses}, {201})
        self.assertEqual(len({body["id"] for _, body, _ in responses}), 1)
        self.assertEqual(self.balance(source), 750)
        self.assertEqual(self.balance(target), 250)
