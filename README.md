# Wallet API

A small API for a wallet. You can create accounts, add money, send money between accounts and check a balance.

Money is stored in paise (100 paise = ₹1). A transfer is refused if the sender doesn't have enough money.

Built with plain Python and SQLite. Nothing to install.

## Run

```bash
python3 -m wallet
```

Runs at `http://localhost:8000`. Data is saved in `wallet.db`, so it's still there after a restart.

Live demo: https://YOUR-SERVICE.onrender.com (free plan, so the first request can take a minute to wake up)

## Test

```bash
python3 -m unittest
```

## Endpoints

| Method | Path | What it does |
|---|---|---|
| POST | `/accounts` | Create an account |
| GET | `/accounts/{id}` | Get an account and its balance |
| POST | `/accounts/{id}/deposits` | Add money |
| POST | `/transfers` | Send money to another account |
| GET | `/accounts/{id}/transactions` | See an account's history |

## Example

### Create an account

`POST /accounts`

```json
{
  "name": "Asha"
}
```

Response `201 Created`

```json
{
  "id": "acc_5c06...",
  "name": "Asha",
  "balance": 0,
  "created_at": "2026-12-02T16:45:10.507Z"
}
```

### Add ₹100

`POST /accounts/acc_5c06.../deposits`

```json
{
  "amount": 10000
}
```

Response `201 Created`

```json
{
  "id": "txn_233d...",
  "type": "deposit",
  "from_account_id": null,
  "to_account_id": "acc_5c06...",
  "amount": 10000,
  "created_at": "2026-12-02T16:46:37.458Z"
}
```

### Send ₹25 to Ravi

`POST /transfers`

```json
{
  "from_account_id": "acc_5c06...",
  "to_account_id": "acc_ac53...",
  "amount": 2500
}
```

Response `201 Created`

```json
{
  "id": "txn_fcb8...",
  "type": "transfer",
  "from_account_id": "acc_5c06...",
  "to_account_id": "acc_ac53...",
  "amount": 2500,
  "created_at": "2026-12-02T16:50:57.658Z"
}
```

### Check the balance

`GET /accounts/acc_5c06...`

Response `200 OK`

```json
{
  "id": "acc_5c06...",
  "name": "Asha",
  "balance": 14701,
  "created_at": "2026-12-02T16:45:10.507Z"
}
```

### Try to send more than you have

`POST /transfers`

```json
{
  "from_account_id": "acc_ac53...",
  "to_account_id": "acc_5c06...",
  "amount": 999999
}
```

Response `409 Conflict`

```json
{
  "error": {
    "code": "insufficient_funds",
    "message": "account acc_ac53... has 5299 paise and cannot send 999999"
  }
}
```

### Send the same request twice

Add an `Idempotency-Key` header:

```
Idempotency-Key: order-1
```

If a request with the same key comes again, the money moves only once. You get the first response back, with the header `Idempotent-Replayed: true`.

You can find all of these requests in `postman/wallet-api.postman_collection.json`.

## What the database looks like

These rows are real data from `wallet.db` after trying the requests above a few times. The ids are shortened to fit.

**accounts**: one row per account, holding its current balance.

| id | name | balance | created_at |
|---|---|---|---|
| acc_be3b… | Asha | 0 | 2026-12-02 16:44:19 |
| acc_5c06… | Asha | 14701 | 2026-12-02 16:45:10 |
| acc_9270… | Ravi | 0 | 2026-12-02 16:45:27 |
| acc_ac53… | Ravi | 5299 | 2026-12-02 16:46:13 |

**ledger**: every deposit and transfer. A refused transfer adds no row.

| id | type | from | to | amount | created_at |
|---|---|---|---|---|---|
| txn_233d… | deposit | — | acc_5c06… | 10000 | 16:46:37 |
| txn_80a9… | deposit | — | acc_5c06… | 10000 | 16:46:43 |
| txn_9c1b… | transfer | acc_5c06… | acc_ac53… | 100 | 16:46:57 |
| txn_1988… | transfer | acc_5c06… | acc_ac53… | 100 | 16:46:59 |
| txn_937d… | transfer | acc_ac53… | acc_5c06… | 1 | 16:48:11 |
| txn_3456… | transfer | acc_5c06… | acc_ac53… | 100 | 16:50:37 |
| txn_fcb8… | transfer | acc_5c06… | acc_ac53… | 2500 | 16:50:57 |
| txn_a991… | transfer | acc_5c06… | acc_ac53… | 2500 | 16:51:07 |

The balances match the ledger:
- **Asha (acc_5c06…):** 20000 in, 5300 out, 1 back from Ravi, so 20000 − 5300 + 1 = **14701**
- **Ravi (acc_ac53…):** 5300 in, 1 out, so 5300 − 1 = **5299**

**idempotency_keys**: requests sent with an `Idempotency-Key`, and the result saved for each one. A retry with the same key gets this saved result back instead of moving money again.

| key | saved result | created_at |
|---|---|---|
| demo-1796230017683 | txn_9c1b… (transfer of 100) | 16:46:57 |
| demo-1796230019449 | txn_1988… (transfer of 100) | 16:46:59 |
| demo-1796230236978 | txn_3456… (transfer of 100) | 16:50:37 |

## Notes

- Two transfers at the same time can't spend the same money. Each transfer locks the database while it checks and updates the balance. One test sends 50 transfers at once to check this.
- Amounts must be whole numbers greater than zero. `10.5`, `"100"` and `-5` are rejected.

## What I'd change

SQLite allows only one write at a time. That keeps it simple and safe, but it would be slow with lots of traffic. I'd move to Postgres and lock only the two accounts involved in a transfer.
