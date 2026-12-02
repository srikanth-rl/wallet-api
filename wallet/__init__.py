"""A small wallet service: accounts with balances in paise, deposits and transfers."""

from .store import Wallet, WalletError

__all__ = ["Wallet", "WalletError"]
