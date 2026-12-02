"""Business rules, tested directly against the Wallet (no HTTP)."""

from __future__ import annotations

from wallet.store import (
    MAX_AMOUNT,
    MAX_BALANCE,
    AccountNotFound,
    BalanceLimitExceeded,
    IdempotencyKeyReused,
    InsufficientFunds,
    InvalidRequest,
    Wallet,
)

from .support import WalletTestCase


class TransferTests(WalletTestCase):
    def test_transfer_moves_money_between_accounts(self) -> None:
        alice = self.open_account(10_000)
        bob = self.open_account(500)

        entry, replayed = self.wallet.transfer(alice, bob, 2_500)

        self.assertFalse(replayed)
        self.assertEqual(entry["type"], "transfer")
        self.assertEqual((entry["from_account_id"], entry["to_account_id"], entry["amount"]), (alice, bob, 2_500))
        self.assertEqual(self.balance(alice), 7_500)
        self.assertEqual(self.balance(bob), 3_000)

    def test_transfer_that_would_overdraw_is_refused_and_changes_nothing(self) -> None:
        alice = self.open_account(1_000)
        bob = self.open_account(0)

        with self.assertRaises(InsufficientFunds):
            self.wallet.transfer(alice, bob, 1_001)

        self.assertEqual(self.balance(alice), 1_000)
        self.assertEqual(self.balance(bob), 0)
        self.assertEqual(len(self.wallet.transactions(alice)), 1)  # just the opening deposit

    def test_transfer_of_the_whole_balance_is_allowed(self) -> None:
        alice = self.open_account(1_000)
        bob = self.open_account()

        self.wallet.transfer(alice, bob, 1_000)

        self.assertEqual(self.balance(alice), 0)
        self.assertEqual(self.balance(bob), 1_000)

    def test_transfer_to_the_same_account_is_rejected(self) -> None:
        alice = self.open_account(1_000)
        with self.assertRaises(InvalidRequest):
            self.wallet.transfer(alice, alice, 100)

    def test_transfer_with_unknown_account_is_rejected(self) -> None:
        alice = self.open_account(1_000)
        with self.assertRaises(AccountNotFound):
            self.wallet.transfer(alice, "acc_missing", 100)
        with self.assertRaises(AccountNotFound):
            self.wallet.transfer("acc_missing", alice, 100)
        self.assertEqual(self.balance(alice), 1_000)

    def test_amount_must_be_a_positive_whole_number_of_paise(self) -> None:
        alice = self.open_account(1_000)
        bob = self.open_account()
        for bad in [0, -1, 1.5, 100.0, "100", None, True, MAX_AMOUNT + 1]:
            with self.subTest(amount=bad), self.assertRaises(InvalidRequest):
                self.wallet.transfer(alice, bob, bad)
            with self.subTest(deposit=bad), self.assertRaises(InvalidRequest):
                self.wallet.deposit(alice, bad)
        self.assertEqual(self.balance(alice), 1_000)


class AccountTests(WalletTestCase):
    def test_new_account_starts_at_zero(self) -> None:
        account, _ = self.wallet.create_account("  Asha  ")
        self.assertEqual(account["balance"], 0)
        self.assertEqual(account["name"], "Asha")
        self.assertEqual(self.wallet.get_account(account["id"]), account)

    def test_account_needs_a_name(self) -> None:
        for bad in [None, "", "   ", 42, "x" * 101]:
            with self.subTest(name=bad), self.assertRaises(InvalidRequest):
                self.wallet.create_account(bad)

    def test_deposit_increases_balance(self) -> None:
        alice = self.open_account()
        self.wallet.deposit(alice, 700)
        self.wallet.deposit(alice, 300)
        self.assertEqual(self.balance(alice), 1_000)

    def test_deposit_into_unknown_account_is_rejected(self) -> None:
        with self.assertRaises(AccountNotFound):
            self.wallet.deposit("acc_missing", 100)

    def test_balance_cannot_exceed_the_ceiling(self) -> None:
        alice = self.open_account()
        for _ in range(MAX_BALANCE // MAX_AMOUNT):
            self.wallet.deposit(alice, MAX_AMOUNT)
        with self.assertRaises(BalanceLimitExceeded):
            self.wallet.deposit(alice, 1)
        self.assertEqual(self.balance(alice), MAX_BALANCE)

    def test_ledger_explains_every_balance(self) -> None:
        alice = self.open_account(5_000)
        bob = self.open_account(1_000)
        self.wallet.transfer(alice, bob, 1_200)
        self.wallet.transfer(bob, alice, 200)

        self.assertEqual([t["type"] for t in self.wallet.transactions(alice)], ["deposit", "transfer", "transfer"])
        self.assertEqual(self.wallet.reconcile(), [])


class IdempotencyTests(WalletTestCase):
    def test_repeated_transfer_with_same_key_moves_money_once(self) -> None:
        alice = self.open_account(1_000)
        bob = self.open_account()

        first, first_replayed = self.wallet.transfer(alice, bob, 300, idempotency_key="pay-1")
        second, second_replayed = self.wallet.transfer(alice, bob, 300, idempotency_key="pay-1")

        self.assertEqual((first_replayed, second_replayed), (False, True))
        self.assertEqual(first, second)
        self.assertEqual(self.balance(alice), 700)
        self.assertEqual(self.balance(bob), 300)

    def test_different_keys_are_different_transfers(self) -> None:
        alice = self.open_account(1_000)
        bob = self.open_account()
        self.wallet.transfer(alice, bob, 300, idempotency_key="pay-1")
        self.wallet.transfer(alice, bob, 300, idempotency_key="pay-2")
        self.assertEqual(self.balance(bob), 600)

    def test_reusing_a_key_for_a_different_request_is_rejected(self) -> None:
        alice = self.open_account(1_000)
        bob = self.open_account()
        self.wallet.transfer(alice, bob, 300, idempotency_key="pay-1")

        with self.assertRaises(IdempotencyKeyReused):
            self.wallet.transfer(alice, bob, 400, idempotency_key="pay-1")
        with self.assertRaises(IdempotencyKeyReused):
            self.wallet.deposit(alice, 300, idempotency_key="pay-1")
        self.assertEqual(self.balance(alice), 700)

    def test_refused_request_is_not_remembered_so_it_can_be_retried(self) -> None:
        alice = self.open_account(100)
        bob = self.open_account()
        with self.assertRaises(InsufficientFunds):
            self.wallet.transfer(alice, bob, 500, idempotency_key="pay-1")

        self.wallet.deposit(alice, 400)
        _, replayed = self.wallet.transfer(alice, bob, 500, idempotency_key="pay-1")

        self.assertFalse(replayed)
        self.assertEqual(self.balance(bob), 500)

    def test_account_creation_and_deposits_are_idempotent_too(self) -> None:
        first, _ = self.wallet.create_account("Asha", idempotency_key="signup-1")
        second, replayed = self.wallet.create_account("Asha", idempotency_key="signup-1")
        self.assertTrue(replayed)
        self.assertEqual(first["id"], second["id"])

        self.wallet.deposit(first["id"], 250, idempotency_key="topup-1")
        self.wallet.deposit(first["id"], 250, idempotency_key="topup-1")
        self.assertEqual(self.balance(first["id"]), 250)


class PersistenceTests(WalletTestCase):
    def test_balances_ledger_and_keys_survive_a_restart(self) -> None:
        alice = self.open_account(1_000)
        bob = self.open_account()
        self.wallet.transfer(alice, bob, 400, idempotency_key="pay-1")

        restarted = Wallet(self.db_path)

        self.assertEqual(restarted.get_account(alice)["balance"], 600)
        self.assertEqual(restarted.get_account(bob)["balance"], 400)
        self.assertEqual(len(restarted.transactions(bob)), 1)
        _, replayed = restarted.transfer(alice, bob, 400, idempotency_key="pay-1")
        self.assertTrue(replayed)
        self.assertEqual(restarted.get_account(alice)["balance"], 600)
