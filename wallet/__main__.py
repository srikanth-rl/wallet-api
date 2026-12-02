"""Run the wallet API: python3 -m wallet [--host HOST] [--port PORT] [--db PATH]"""

from __future__ import annotations

import argparse
import os

from .server import make_server
from .store import Wallet


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python3 -m wallet", description="Run the wallet HTTP API.")
    parser.add_argument("--host", default=os.environ.get("HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8000")))
    parser.add_argument("--db", default=os.environ.get("WALLET_DB", "wallet.db"), help="SQLite file (default: wallet.db)")
    args = parser.parse_args(argv)

    server = make_server(Wallet(args.db), args.host, args.port)
    print(f"Wallet API listening on http://{args.host}:{args.port} (data in {args.db})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
