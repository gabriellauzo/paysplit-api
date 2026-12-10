# Tool Choices

Every tool, sandbox, platform, language and framework used in PaySplit, why it was chosen, and what was considered instead. Everything runs on free tiers or free sandboxes, in test mode.

## Summary

| Area | Choice | Main reason |
|---|---|---|
| Language | Python 3.14 | Fast to write, and the language I know best for backend work |
| API framework | FastAPI | Validates input automatically and generates the OpenAPI spec and `/docs` for free |
| Data access | SQLAlchemy | One set of models for SQLite locally and Postgres when deployed |
| Database (local) | SQLite | Zero setup, one file |
| Database (deployed) | Neon Postgres (free) | Render's free disk resets on every deploy, so data needs an external database |
| Payments | Paystack sandbox | Nigerian rail, test mode, signed webhooks, supports collections and transfers |
| KYC | Dojah sandbox | NIN and BVN lookups with a free sandbox |
| Email | Mailtrap (sandbox SMTP) | Real SMTP flow with no mail ever reaching real people |
| Hosting | Render (free web service) | Simple Git-based deploys and a public URL for webhooks |
| Tests | pytest + FastAPI TestClient | Fast tests against a temporary database |
| Auth | bcrypt + PyJWT | Standard, well-reviewed password hashing and signed tokens |
| HTTP client | httpx | Timeouts and a clean API for provider calls |

## Language and framework

**Python and FastAPI.** FastAPI uses type hints and Pydantic to validate every request, which supports the brief's "validated inputs" requirement. It also builds the OpenAPI specification automatically, so the documentation can never drift from the code. A frontend or mobile team can generate clients from `openapi.json`.

Considered: Django REST Framework (heavier, more setup for a small API) and Go (not chosen, because I am still learning it and the deadline was short).

## Data

**SQLAlchemy.** The same models run on SQLite and Postgres, so tests and local work use a file database and the live app uses Neon. Money is stored as integer kobo (`BigInteger`), never floats. Business rules that must never break are also enforced by the database: one rule per destination (unique constraints), a rule has exactly one destination (check constraint), unique payment references, and unique transfer references.

**Why Neon and not Render's database.** I wanted a database that keeps data across deploys and is free. SQLite on Render's free tier would lose data on every redeploy.

Considered: MySQL (already installed on my machine, but I found no free host for it that fit the deadline, and developing on one database while deploying on another hides bugs).

## Payments: Paystack sandbox

Paystack gives a test mode with hosted checkout, signed webhooks (HMAC-SHA512 over the raw body), and APIs for customers, virtual accounts and transfers. The webhook signature check and the unique payment reference are what make duplicate or forged events harmless.

**What I learned about account limits.** Paystack replied that dedicated virtual accounts were not available for this test account, and its Transfers feature is not available to Starter Business accounts. So income is started with a real Paystack test payment (`/admin/pay-in`) that arrives through the same signed webhook, and the transfer failure path was verified live while the success path is covered by signed-event tests. Both are documented in the README.

Considered: Flutterwave. It was not chosen because Paystack's documentation and test tools covered everything I needed, and switching mid-project would have cost time.

## KYC: Dojah sandbox

Dojah offers NIN and BVN lookups with a free sandbox and predictable test data, which matches the Nigerian KYC path in the brief. Sandbox and production credentials are separate.

Considered: Prembly (signup required a work email at the time), Smile ID (its sandbox only offers NIN and BVN once the account is verified and a wallet is funded, which breaks the free-tools rule), and Didit. Liveness is the one KYC requirement not implemented. It is listed as a known limitation.

## Email: Mailtrap

Mailtrap's sandbox SMTP catches test emails in a fake inbox, so verification, reset and receipt emails exercise a real SMTP flow without sending anything to real addresses. If the credentials are missing, the app skips email instead of failing.

## Hosting and deployment: Render

Render deploys from GitHub on every push and gives a public HTTPS URL, which Paystack needs for webhooks. The free tier sleeps when idle, so the first request after a pause is slow. That is noted in the README.

## Testing: pytest

Tests run against a temporary SQLite database with no network calls, so they are fast and repeatable. They check the money rules: the split examples, percentages from the original income, idempotency, debits equal credits, webhook signatures and duplicates, transfer success and failure settlement, limits with Run Now, rate limiting, email verification, password reset, history, receipt and CSV.

## Security-related choices

- Passwords are hashed with bcrypt. Verification and reset tokens are single use and stored only as hashes.
- Every protected endpoint checks the token, and every query is scoped to the signed-in user, so one user cannot read another user's data.
- Secrets are read from environment variables and kept out of the repository and logs. Admin access comes from an environment-controlled allow-list.
- Account numbers are masked in receipts. Failed KYC attempts never downgrade an already approved user.
- Sensitive actions are written to an audit log. Login and other sensitive endpoints are rate limited.

## Architecture choices

- **Ports and adapters.** `PaymentProvider` and `VerificationProvider` interfaces keep Paystack and Dojah behind small adapters, with a region router. The split engine, ledger and transfer logic never talk to a vendor directly.
- **Books first, money second.** A split and its ledger entries are committed before any transfer is sent. Beneficiary money waits in an `in_transit` account until the provider confirms it.
- **Idempotency everywhere.** The payment reference is the key for a split, and each transfer has a stored reference, so retries cannot pay twice.
- **Reconciliation.** A timeout is never treated as a failure. Pending transfers are checked against the provider, and a reversal entry (never an edit) returns money after a failure.
- **No client-supplied income.** The only way money enters the system is a signed provider event.

## Trade-offs and what I would change with more time

- Add liveness to KYC (a second adapter beside the NIN and BVN check).
- Replace the in-memory rate limiter with a shared store such as Redis.
- Add per-attempt transfer retry records and structured JSON logging.
- Upgrade the Paystack account type to test transfers end to end, and keep the signed-event tests as regression tests.
- Add a close-wallet flow, PDF statements, notification preferences and a user data export.