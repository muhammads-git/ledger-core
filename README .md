# LedgerCore: Double-Entry Wallet API

LedgerCore is a wallet API built around one idea: **money must never be created, lost, or spent twice.**

It records every movement of money in an append-only ledger, locks accounts so concurrent requests cannot overspend, and uses idempotency keys so a retried request cannot run twice. The app and its database run in isolated Docker containers.

> **Project status:** This is an engineering project that demonstrates core wallet, ledger, and banking-system patterns. It is not presented as a production-ready banking platform. A production deployment would need further security review, operational controls, monitoring, reconciliation, backup and recovery procedures, and load testing.

**In one minute**

- Balances are **calculated from ledger entries**, not stored in a column.
- Every transfer writes a debit and a credit that **sum to zero**.
- Accounts are **locked row by row, in a fixed order**, so simultaneous withdrawals and opposite transfers are safe.
- Transfers accept an **`Idempotency-Key`**, so a retry replays the first response instead of moving money again.
- Money uses **`Decimal` in Python and `NUMERIC(12, 2)` in PostgreSQL**, never floats.
- Behaviour is **proven with concurrency and idempotency tests** against PostgreSQL.

---

## Contents

- [What problem does this project solve?](#what-problem-does-this-project-solve)
- [System architecture](#system-architecture)
- [Core design: a double-entry ledger](#core-design-a-double-entry-ledger)
- [How each operation works](#how-each-operation-works)
- [Engineering decisions](#engineering-decisions)
- [Testing and evidence](#testing-and-evidence)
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

A wallet API is not just CRUD around a `balance` field. It must preserve money when requests fail, arrive more than once, or run at the same time.

| Problem | What can go wrong? | Design response |
|---|---|---|
| Mutable balance updates | The balance drifts away from the transaction history | Record movements in a ledger and derive the balance |
| Concurrent requests | Two withdrawals read the same old balance and both succeed | Lock the account row before checking the balance |
| Client retries | A transfer commits, the response is lost, the client retries, and the money moves twice | Use an idempotency key and store the first response |

The central goal:

**A successful financial operation must be recorded atomically, stay auditable, and never spend the same funds twice.**

---

## System architecture

```mermaid
flowchart TD
    Client["Client"] --> API["FastAPI routers"]
    API --> AUTH["Auth: JWT access token plus refresh token rotation"]
    API --> OPS["Wallet operations: deposit, withdraw, transfer"]
    OPS --> IDEM["Idempotency guard on transfers"]
    OPS --> LOCK["Row-level locks: SELECT FOR UPDATE"]
    OPS --> LEDGER["Ledger writer: transaction plus ledger entries"]
    AUTH --> PG[("PostgreSQL")]
    IDEM --> PG
    LOCK --> PG
    LEDGER --> PG
```

Every request is authenticated first. Wallet operations then lock the accounts they touch, write the transaction and ledger entries, and commit once. PostgreSQL is the single source of truth.

---

## Core design: a double-entry ledger

A basic wallet tutorial updates a balance directly:

```python
account.balance += amount
account.balance -= amount
```

That makes the balance the primary record. It becomes hard to explain exactly how an account reached its balance, or to rebuild the history after an application error.

LedgerCore records each movement as a ledger entry and calculates the balance from those entries:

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

```text
Alice:  -100.00
Bob:    +100.00
----------------
Total:     0.00
```

This gives the system a journal of financial movements instead of a manually updated balance field.

> **Scope note:** Transfers are the fully balanced, two-entry case. In this version, deposits and withdrawals are single entries that move money across the system boundary (money entering or leaving the wallet system). Routing them through a system cash account, so that every transaction sums to zero, is on the [roadmap](#roadmap).

---

## How each operation works

All three operations follow the same rule: **write the transaction and its ledger entries together, and commit once.** If anything fails before the commit, the database rolls back the whole operation.

### Deposit

```mermaid
flowchart TD
    A["Client: POST /transaction/deposit"] --> B["Authenticate JWT and validate amount greater than 0"]
    B --> C["Load the user's account"]
    C --> D["Create transaction record: type deposit"]
    D --> E["Insert ledger entry: positive amount"]
    E --> F["Mark transaction COMPLETED and commit once"]
    F --> G["Return 200 with transaction details"]
```

A deposit can never overspend, so it needs no balance check.

### Withdraw

```mermaid
flowchart TD
    A["Client: POST /transaction/withdraw"] --> B["Authenticate JWT and validate amount greater than 0"]
    B --> C["Load the user's account"]
    C --> D["Lock the account row: SELECT FOR UPDATE"]
    D --> E["Balance = SUM of ledger entries"]
    E --> F{"Balance is at least the amount?"}
    F -- No --> G["Return 400 Insufficient funds, nothing written"]
    F -- Yes --> H["Create transaction record: type withdraw"]
    H --> I["Insert ledger entry: negative amount"]
    I --> J["Commit once, lock released"]
    J --> K["Return 200 with transaction details"]
```

The lock is what makes the balance check trustworthy. Without it, two requests could both read the same old balance.

### Transfer

```mermaid
flowchart TD
    A["Client: POST /transaction/transfer with Idempotency-Key header"] --> B["Authenticate and validate request"]
    B --> C{"Key already used by this user?"}
    C -- "Yes, same payload hash" --> R1["Return the stored response, no new transfer"]
    C -- "Yes, different payload hash" --> R2["Reject with conflict"]
    C -- "No, new key" --> D["Load sender and receiver accounts"]
    D --> E["Lock both rows in ascending account ID order"]
    E --> F["Sender balance = SUM of ledger entries"]
    F --> G{"Enough funds?"}
    G -- No --> R3["Return 400, roll back"]
    G -- Yes --> H["Create transaction record"]
    H --> I["Debit sender: negative ledger entry"]
    H --> J["Credit receiver: positive ledger entry"]
    I --> K["Store idempotency record and response"]
    J --> K
    K --> L["Commit once"]
    L --> M["Return 200 with transaction details"]
```

The transaction record, both ledger entries, and the idempotency record are committed in the **same database transaction**. A partial transfer cannot exist.

### Read operations

- `GET /transaction/history` returns the signed-in user's transactions.
- `GET /transaction/{transaction_id}` returns one transaction, only if it belongs to the signed-in user.
- `GET /v1/api/accounts` returns the user's account details.

---

## Engineering decisions

### 1. Derived balances instead of a mutable balance column

**Problem**

If the application updates a balance column separately from the transaction history, the two can drift apart.

**Design**

LedgerCore calculates the balance from the ledger entries:

```sql
SELECT COALESCE(SUM(amount), 0)
FROM ledger_entries
WHERE account_id = :account_id;
```

**Why this design?**

- The ledger records the movements that explain the balance.
- Transaction history and the balance come from the same records.
- The journal is a base for audits, reversals, and reconciliation.

**Trade-off**

`SUM()` gets slower as the ledger grows. A production system could add balance snapshots or cached balances, but they must be reconciled against the ledger.

### 2. Row-level locking and deadlock prevention

**Problem: the double-spend race**

An account has **1,000 PKR**, and five withdrawal requests of **800 PKR** arrive together. Without coordination, several of them can read the same starting balance before any of them commits.

```mermaid
sequenceDiagram
    participant R1 as Request 1
    participant R2 as Request 2
    participant DB as PostgreSQL
    R1->>DB: Lock account row
    R2->>DB: Lock account row
    Note over R2,DB: Request 2 waits for the lock
    R1->>DB: Balance is 1000, withdraw 800, commit
    DB-->>R2: Lock granted
    R2->>DB: Balance is 200, withdraw 800 refused
```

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

Locking two accounts adds another risk. If one request locks A then B, while another locks B then A, each waits for the other. That is a deadlock.

**Design: deterministic lock ordering**

For every two-account transfer:

1. Collect both account IDs.
2. Sort them in ascending order.
3. Acquire the row locks in that order.
4. Use the locked records for the balance check and the ledger writes.

A to B and B to A now request the same two locks in the same order.

Consistent lock ordering removes the circular-wait pattern for transfers that follow this protocol. It is not a blanket guarantee against every possible database deadlock.

### 3. Idempotency and safe retries

**Problem: the lost-response scenario**

```mermaid
sequenceDiagram
    participant C as Client
    participant API as LedgerCore
    participant DB as PostgreSQL
    C->>API: Transfer 100 with key abc
    API->>DB: Commit transfer and store response
    API--xC: Response lost in the network
    C->>API: Retry with the same key abc
    API->>DB: Key found, payload hash matches
    API-->>C: Original stored response, no second transfer
```

Without idempotency, the retry would run the transfer a second time.

**Design: an idempotency key**

The client sends an `Idempotency-Key` header. If it retries the same operation, it reuses the same key.

The server ties the key to the authenticated user and a hash of the request payload.

| Retry condition | Server behaviour |
|---|---|
| Same user, same key, same payload | Return the previously stored response |
| Same user, same key, different payload | Reject the request with a conflict |
| New key | Treat it as a new operation |

The request hash is a fingerprint for comparing payloads. It is not encryption.

The idempotency record stores the request hash, the transaction reference, and the original response status and body.

A database uniqueness constraint on `(user_id, idempotency_key)` matters because two identical requests can arrive at the same moment.

**Why store the response?**

Returning the original response makes a retry look like a replay of the first success, instead of creating another transaction.

### 4. Decimal precision for money

**Problem**

Binary floating-point types cannot represent every decimal fraction exactly. That is unacceptable for financial arithmetic.

**Design**

- PostgreSQL uses `NUMERIC(12, 2)` for amounts.
- Python uses `Decimal` for calculations.
- Amounts are serialized as strings in JSON responses where needed.

### 5. Account types as a separate table

Categories such as `SAVINGS`, `CHECKINGS`, and `SYSTEM_FEES` live in an `account_types` table that accounts reference.

This keeps type metadata separate from individual accounts and lets new types be added without touching every account row.

### 6. Refresh-token handling

```mermaid
sequenceDiagram
    participant C as Client
    participant API as FastAPI
    participant DB as PostgreSQL
    C->>API: POST /api/login with email and password
    API->>DB: Verify user and store refresh token
    API-->>C: Access token in body, refresh token in httpOnly cookie
    C->>API: Requests with Authorization Bearer token
    Note over C,API: Access token expires
    C->>API: POST /refresh, cookie sent automatically
    API->>DB: Is the token valid and not revoked?
    API->>DB: Revoke old token, store new token
    API-->>C: New access token and new refresh cookie
```

The authentication design uses:

- Short-lived JWT access tokens sent as Bearer tokens.
- Refresh tokens stored in `httpOnly` cookies.
- Database-backed refresh-token records with expiry and revocation state.
- Rotation: each successful refresh revokes the old token and issues a new one, so a stolen refresh token stops working after its first legitimate use.

`httpOnly` stops browser JavaScript from reading the cookie, but it does not remove every form of session theft or cross-site request risk. Cookie settings, CSRF protection, HTTPS, token lifecycle handling, and deployment configuration still matter.

---

## Testing and evidence

Concurrency and retry behaviour should be tested against PostgreSQL, not guessed from sequential requests.

The tests use `pytest`, FastAPI's `TestClient`, `ThreadPoolExecutor`, and `threading.Barrier` to start competing requests at nearly the same moment.

### Concurrency tests

#### Test 1: simultaneous withdrawals

**Scenario**

- Initial account balance: **1,000.00 PKR**
- Five concurrent requests each try to withdraw **800.00 PKR**

**Expected invariant**

Only one withdrawal can succeed. The others see the updated balance after getting the account lock and fail for insufficient funds.

**Observed result**

- One request returned HTTP 200.
- Four requests returned HTTP 400.
- Final ledger balance: **200.00 PKR**.

#### Test 2: opposite-direction transfers

**Test file:** `api/tests/test_concurrent_opposite_transfers.py`

**Scenario**

- Account A starts with **1,000.00 PKR**.
- Account B starts with **1,000.00 PKR**.
- A to B transfers **100.00 PKR**.
- B to A transfers **100.00 PKR**.
- Both requests start concurrently.

**Expected invariants**

- Both transfers complete.
- Both balances return to 1,000.00 PKR.
- Each transfer has a debit and a credit entry.
- The entries for each transfer sum to zero.

**Observed result**

- Both requests returned HTTP 200.
- Two transactions and four ledger entries were created.
- Both final balances were 1,000.00 PKR.
- The ledger-balance checks passed.

**Terminal output from the recorded run**

Command:

```powershell
pytest -v -s api/tests/test_concurrent_opposite_transfers.py
```

Output:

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

**How to read this evidence:** this is a successful run of one specific two-transfer scenario. It shows the locking strategy worked in that execution. One run does not prove that every possible concurrent schedule is deadlock-free.

### Idempotency tests

**Test file:** `api/tests/test_idempotency.py`

These three tests cover the retry behaviours described in [decision 3](#3-idempotency-and-safe-retries).

#### Test 3: same key, same payload

**Scenario**

- User A starts with **1,000.00 PKR**.
- User B starts with **500.00 PKR**.
- The client sends a transfer of **100.00 PKR**.
- The same request is sent again with the same `Idempotency-Key`.

**Expected behaviour**

- Both requests return HTTP 200.
- The second request returns the previously stored response.
- The transfer executes only once.

**Verification**

The test compares both response payloads and checks the final ledger-derived balances:

| Account | Expected final balance |
|---|---:|
| User A | 900.00 PKR |
| User B | 600.00 PKR |

#### Test 4: same key, different payload

**Scenario**

- The first request transfers **100.00 PKR**.
- The second request uses the same key but changes the amount to **200.00 PKR**.

**Expected behaviour**

The server rejects the second request. An existing idempotency key cannot be reused with a different payload.

#### Test 5: different key, same payload

**Scenario**

- The client sends a transfer of **100.00 PKR**.
- The same payload is sent again with a different idempotency key.

**Expected behaviour**

- Both requests are treated as separate operations.
- Both transfers succeed.
- The final balances reflect two transfers:

| Account | Initial balance | Expected final balance |
|---|---:|---:|
| User A | 1,000.00 PKR | 800.00 PKR |
| User B | 500.00 PKR | 700.00 PKR |

### Run the tests

Full suite:

```bash
pytest -v -s
```

Opposite-direction transfers only:

```bash
pytest -v -s api/tests/test_concurrent_opposite_transfers.py
```

Simultaneous withdrawals only:

```bash
pytest -v -s api/tests/test_withdraw.py
```

Idempotency only:

```powershell
pytest -v -s api/tests/test_idempotency.py
```

The idempotency tests verify three retry behaviours: replaying an identical request, rejecting a conflicting payload, and running a new operation when a different key is supplied.

---

## Database model

```mermaid
erDiagram
    USERS ||--o{ ACCOUNTS : owns
    ACCOUNT_TYPES ||--o{ ACCOUNTS : classifies
    ACCOUNTS ||--o{ TRANSACTIONS : initiates
    TRANSACTIONS ||--|{ LEDGER_ENTRIES : contains
    ACCOUNTS ||--o{ LEDGER_ENTRIES : holds
    USERS ||--o{ REFRESH_TOKENS : has
    USERS ||--o{ IDEMPOTENCY_RECORDS : makes
    TRANSACTIONS ||--o| IDEMPOTENCY_RECORDS : "recorded by"
```

| Table | Responsibility |
|---|---|
| `users` | User identity and password hash |
| `account_types` | Account category metadata |
| `accounts` | User wallet accounts, currency, status, and account-type reference |
| `transactions` | Transaction header and lifecycle information |
| `ledger_entries` | Signed monetary movements tied to accounts and transactions |
| `refresh_tokens` | Refresh-token state, expiry, and revocation |
| `idempotency_records` | Idempotency key, request fingerprint, transaction reference, and stored response |

The ledger uses signed amounts: negative values are debits and positive values are credits. For a balanced transfer, the entries net to zero.

---

## API reference

| Method | Path | Purpose | Auth |
|---|---|---|---|
| POST | `/api/register` | Create a user | No |
| POST | `/api/login` | Log in. Returns an access token and sets the refresh cookie | No |
| POST | `/refresh` | Rotate the refresh token and return a new access token | Refresh cookie |
| POST | `/v1/api/accounts` | Create a wallet account | Bearer token |
| GET | `/v1/api/accounts` | Get account details | Bearer token |
| POST | `/transaction/deposit` | Add funds | Bearer token |
| POST | `/transaction/withdraw` | Remove funds. Balance check under a row lock | Bearer token |
| POST | `/transaction/transfer` | Move funds between accounts. Send an `Idempotency-Key` header | Bearer token |
| GET | `/transaction/history` | List the user's transactions | Bearer token |
| GET | `/transaction/{transaction_id}` | Get one transaction | Bearer token |

Protected routes expect:

```text
Authorization: Bearer <access_token>
```

Interactive docs are available at `/docs` when the app is running.

---

## Technology stack

| Layer | Technology | Purpose |
|---|---|---|
| Framework | FastAPI | REST API |
| Server | Uvicorn | ASGI server |
| Database | PostgreSQL | Ledger and all application data |
| ORM | SQLAlchemy | Models, queries, row locking |
| Migrations | Alembic | Schema version control |
| Validation | Pydantic | Request and response schemas |
| Auth | JWT, password hashing | Access tokens, refresh-token rotation |
| Testing | pytest, TestClient, ThreadPoolExecutor | Concurrency and idempotency tests |
| Containers | Docker, Docker Compose | Isolated app and database |

---

## Docker architecture

```mermaid
flowchart LR
    Client["Client or pytest"] -->|"HTTP on port 8000"| API["api container: FastAPI and Uvicorn"]
    API -->|"SQL over the internal network"| DB[("db container: PostgreSQL")]
    DB --- VOL[("Named volume: database files")]
```

The API and PostgreSQL run in separate containers on a private network. A named volume keeps the database files when containers restart.

---

## Run with Docker Compose

**Requirements:** Docker and Docker Compose.

```bash
# 1. Clone
git clone https://github.com/muhammads-git/ledger-core.git
cd ledger-core

# 2. Create your environment file and fill in the values
cp .env.example .env

# 3. Build and start the app and database
docker compose up --build

# 4. Apply database migrations (in a second terminal)
docker compose exec api alembic upgrade head
```

Open `http://localhost:8000/docs` to try the API.

---

## Run locally without Docker

**Requirements:** Python 3.11 or newer, PostgreSQL.

```bash
# 1. Clone
git clone https://github.com/muhammads-git/ledger-core.git
cd ledger-core

# 2. Virtual environment
python -m venv venv
source venv/bin/activate        # Windows: venv\Scripts\activate

# 3. Install dependencies
pip install -r requirements.txt

# 4. Environment variables
cp .env.example .env            # then fill in the values

# 5. Create the database, then run migrations
alembic upgrade head

# 6. Start the API
uvicorn api.main:app --reload
```

Environment variables (see `.env.example`):

```text
DATABASE_URL=
SECRET_KEY=
ALGORITHM=HS256
```

Never commit your real `.env` file.

---

## Roadmap

- Route deposits and withdrawals through a system cash account, so every transaction nets to zero.
- Transaction fees: a third ledger entry to a `SYSTEM_FEES` account on each transfer.
- Reversal transactions instead of edits, keeping the ledger append-only.
- Balance snapshots with a reconciliation job that checks them against the ledger.
- Pagination on transaction history.
- Rate limiting per account.
- Account freezing.
- GitHub Actions to run the test suite on every push.
- Load testing the transfer path.

---

## What this project demonstrates

- **Data modelling:** an append-only double-entry ledger with derived balances.
- **Correctness under concurrency:** row-level locks and deterministic lock ordering, backed by tests that run competing requests against PostgreSQL.
- **Safe retries:** idempotency keys with payload hashing and stored responses.
- **Money handling:** `Decimal` and `NUMERIC`, never floats.
- **Authentication design:** short-lived access tokens, httpOnly refresh cookies, and rotation with revocation.
- **Engineering honesty:** documented trade-offs and limits, instead of claiming production readiness.