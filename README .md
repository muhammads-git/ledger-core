# LedgerCore — Double-Entry Wallet API

A wallet backend built with **FastAPI, PostgreSQL, SQLAlchemy, and Docker**. The project focuses on financial correctness: recording money movement as an append-only ledger, protecting balance checks under concurrent requests, making client retries safe with idempotency, and running the application and database in isolated containers.

> **Project status:** This is an engineering project demonstrating core wallet, ledger, and containerization patterns. It is not presented as a production-ready banking platform. Production deployment would require further security review, operational controls, monitoring, reconciliation, backup and recovery procedures, and load testing.

---

## Contents

- [What problem does this project solve?](#what-problem-does-this-project-solve)
- [Core design: a double-entry ledger](#core-design-a-double-entry-ledger)
- [How a transfer works](#how-a-transfer-works)
- [Engineering decisions](#engineering-decisions)
- [Concurrency testing and evidence](#concurrency-testing-and-evidence)
- [Database model](#database-model)
- [API reference](#api-reference)
- [Technology stack](#technology-stack)
- [Docker architecture](#docker-architecture)
- [Run with Docker Compose](#run-with-docker-compose)
- [Run locally without Docker](#run-locally-without-docker)
- [Roadmap](#roadmap)
- [What this project demonstrates](#what-this-project-demonstrates)

---

## What problem does this project solve?

A wallet API is not just CRUD around a `balance` field. It must preserve money when requests fail, arrive more than once, or execute at the same time.

This project explores three important failure scenarios:

| Problem | What can go wrong? | Design response |
|---|---|---|
| Mutable balance updates | A balance can become inconsistent with transaction history | Record movements in a ledger and derive the balance |
| Concurrent requests | Two withdrawals may both read the same old balance and overspend it | Lock the account row before checking the balance |
| Client retries | A transaction may commit even though the client never receives the response; retrying can duplicate it | Use an idempotency key and store the original response |

The central design goal is simple:

**A successful financial operation must be recorded atomically, remain auditable, and not spend the same funds twice.**

## Core design: a double-entry ledger

A basic wallet tutorial often updates a balance directly:

```python
account.balance += amount
account.balance -= amount
```

That is easy to start with, but it makes the balance itself the primary record. It becomes harder to explain exactly how the account reached its current balance and to reconstruct the history after an application error.

LedgerCore instead records each movement as ledger entries. The account balance is calculated from those entries:

```sql
SELECT COALESCE(SUM(amount), 0)
FROM ledger_entries
WHERE account_id = :account_id;
```

For a transfer of **100.00 PKR** from Alice to Bob:

| Account | Ledger movement | Meaning |
|---|---:|---|
| Alice | -100.00 | Debit |
| Bob | +100.00 | Credit |
| **Net movement** | **0.00** | **The transfer balances** |

Each transfer creates a transaction record and corresponding ledger entries. The entries for the transfer must sum to zero:

```text
Alice:  -100.00
Bob:    +100.00
----------------
Total:     0.00
```

This gives the system a journal of financial movements instead of relying on a manually updated balance field.

## How a transfer works

The transfer endpoint follows this high-level sequence:

```text
Client
  |
  | POST /transaction/transfer
  v
Authenticate and validate request
  |
  v
Check idempotency key
  |
  v
Load sender and receiver accounts
  |
  v
Lock both account rows in ascending account-ID order
  |
  v
Calculate sender's ledger balance
  |
  v
Verify sufficient funds
  |
  v
Create transaction record
  |
  +----> Debit sender ledger entry
  |
  +----> Credit receiver ledger entry
  |
  v
Store idempotency response
  |
  v
Commit once
  |
  v
Return response
```

The transaction record, both ledger entries, and the idempotency record should be committed in the **same database transaction**. If the operation fails before commit, the database should roll back the complete operation rather than leave a partial transfer.

---

## Engineering decisions

### 1. Derived balances instead of a mutable balance column

**Problem**

If the application updates a balance column separately from its transaction history, those two representations can drift apart.

**Design**

LedgerCore calculates an account's balance from its ledger entries:

```sql
SELECT COALESCE(SUM(amount), 0)
FROM ledger_entries
WHERE account_id = :account_id;
```

**Why this design?**

- The ledger records the movements that explain the balance.
- Transaction history and balance calculation use the same underlying records.
- The journal provides a foundation for audits, reversals, and reconciliation.

**Trade-off**

Calculating a balance with `SUM()` can become more expensive as the ledger grows. A production system may introduce carefully maintained balance snapshots or cached balances, but those must be reconciled against the ledger.

### 2. Row-level locking and deadlock prevention

**Problem: the double-spend race**

Suppose an account has **1,000 PKR** and five withdrawal requests arrive together. Each request asks to withdraw **800 PKR**.

Without coordination, multiple requests could read the same initial balance before any of them commits.

**Design: pessimistic row-level locking**

The application locks the account row before calculating the balance:

```python
account = (
    db.query(Account)
    .filter(Account.id == account_id)
    .with_for_update()
    .first()
)
```

In PostgreSQL, a competing transaction that needs a conflicting lock waits until the current transaction releases it.

**Problem: opposite-direction transfers**

Locking two accounts introduces another risk. If one request locks A and then B, while another locks B and then A, each can wait for the other: a deadlock.

**Design: deterministic lock ordering**

For every two-account transfer:

1. Collect both account IDs.
2. Sort them in ascending order.
3. Acquire the row locks in that order.
4. Use the locked account records for the balance check and ledger operation.

Both A → B and B → A therefore request the same pair of locks in the same order.

Consistent lock ordering prevents the circular-wait pattern for transfers following this locking protocol. It is not a blanket guarantee against every possible database deadlock.

### 3. Idempotency and safe retries

**Problem: the lost-response scenario**

1. A client sends a transfer request.
2. The server processes and commits the transfer.
3. The response is lost because the client's network connection drops.
4. The client cannot tell whether the transfer succeeded.
5. The client retries.
6. Without idempotency, the server may execute the transfer a second time.

**Design: an idempotency key**

The client sends an `Idempotency-Key` header with the request. If it retries the same operation, it must reuse the same key.

The server associates the key with the authenticated user and a hash of the request payload.

| Retry condition | Server behaviour |
|---|---|
| Same user, same key, same request payload | Return the previously stored response |
| Same user, same key, different request payload | Reject the request with a conflict |
| New key | Treat it as a new operation |

The request hash is a fingerprint used to compare payloads; it is not encryption.

The idempotency record stores information such as the request hash, transaction reference, original response status, and response payload.

A database uniqueness constraint on `(user_id, idempotency_key)` is important because two identical requests can arrive concurrently.

**Why store the response?**

Returning the original response makes a retry behave like a replay of the first successful operation, rather than creating another transaction.

### 4. Decimal precision for money

**Problem**

Binary floating-point types cannot represent every decimal fraction exactly. That is unacceptable for financial arithmetic.

**Design**

- PostgreSQL uses `NUMERIC(12, 2)` for monetary amounts.
- Python uses `Decimal` for calculations.
- Monetary values are serialized as strings in JSON responses where needed.

This avoids introducing floating-point rounding errors into financial calculations.

### 5. Account types as a separate table

Account categories such as `SAVINGS`, `CHECKINGS`, and `SYSTEM_FEES` are represented through an `account_types` table referenced by accounts.

This keeps account-type metadata separate from individual account records and makes it possible to add or configure account types without changing every account row.

### 6. Refresh-token handling

The authentication design uses:

- Short-lived JWT access tokens sent as Bearer tokens.
- Refresh tokens stored in `httpOnly` cookies.
- Database-backed refresh-token records, including expiry and revocation state.
- Refresh-token rotation when a refresh operation succeeds.

`httpOnly` prevents browser JavaScript from reading the cookie, but it does not eliminate every form of session theft or cross-site request risk. Cookie settings, CSRF protections, HTTPS, token lifecycle handling, and deployment configuration still matter.

---

## Concurrency testing and evidence

Concurrency behaviour should be tested against PostgreSQL, not inferred from sequential requests.

The tests use `pytest`, FastAPI's `TestClient`, `ThreadPoolExecutor`, and `threading.Barrier` to start competing requests close together.

### Test 1: simultaneous withdrawals

**Scenario**

- Initial account balance: **1,000.00 PKR**
- Five concurrent requests each attempt to withdraw **800.00 PKR**

**Expected invariant**

Only one withdrawal can succeed. The remaining requests should see the updated balance after obtaining the account lock and fail for insufficient funds.

**Observed result from the test scenario**

- One request returned HTTP 200.
- Four requests returned HTTP 400.
- Final ledger balance: **200.00 PKR**.

### Test 2: opposite-direction transfers

**Test file:** `api/tests/test_concurrent_opposite_transfers.py`

**Scenario**

- Account A starts with **1,000.00 PKR**.
- Account B starts with **1,000.00 PKR**.
- A → B transfers **100.00 PKR**.
- B → A transfers **100.00 PKR**.
- Both requests are started concurrently.

**Expected invariants**

- Both transfers complete.
- Both account balances return to 1,000.00 PKR.
- Each transfer has a debit and a credit entry.
- The entries for each transfer sum to zero.

**Observed result**

- Both requests returned HTTP 200.
- Two transactions were created.
- Four ledger entries were created.
- Both final balances were 1,000.00 PKR.
- The test's ledger-balance checks passed.

### Actual terminal output — opposite-direction transfer test

Command:

```powershell
pytest -v -s api/tests/test_concurrent_opposite_transfers.py
```

Output from the recorded run:

```text
============================= test session starts =============================
platform win32 -- Python 3.13.5, pytest-9.2.0
rootdir: D:\walletAPI
collected 1 item

api/tests/test_concurrent_opposite_transfers.py::test_concurrent_opposite_transfers

[Deadlock Test]
A -> B: 200 {"message":"Transfer successful","details":{"transaction_id":44,"amount":"100.00","status":"COMPLETED"}}
B -> A: 200 {"message":"Transfer successful","details":{"transaction_id":45,"amount":"100.00","status":"COMPLETED"}}
[Deadlock Test] Both transfers completed.
[Deadlock Test] Both balances: Rs. 1000.00
[Deadlock Test] Ledger entries balanced.
PASSED

======================== 1 passed, 1 warning in 3.65s =========================
```

The warning was a pytest/AnyIO deprecation warning. The test itself passed.

**How to interpret this evidence:** This is a successful run of the specific two-transfer scenario. It is useful evidence that the locking strategy worked in that execution, but one run does not prove that every possible concurrent schedule is deadlock-free.

### Run the tests

Run the complete test suite:

```bash
pytest -v -s
```

Run the opposite-direction transfer test alone:

```bash
pytest -v -s api/tests/test_concurrent_opposite_transfers.py
```

Run the withdrawal concurrency test alone:

```bash
pytest -v -s api/tests/test_withdraw.py
```

---

## Database model

The main entities and their responsibilities:

| Table | Responsibility |
|---|---|
| `users` | User identity and password hash |
| `account_types` | Account category metadata |
| `accounts` | User wallet accounts, currency, status, and account-type reference |
| `transactions` | Transaction/event header and lifecycle information |
| `ledger_entries` | Signed monetary movements associated with accounts and transactions |
| `refresh_tokens` | Refresh-token state, expiry, and revocation |
| `idempotency_records` | Idempotency key, request fingerprint, transaction reference, and stored response |

The ledger uses signed amounts: negative values represent debits and positive values represent credits. For each balanced transfer, the associated entries net to zero.

---

## API reference

### Authentication