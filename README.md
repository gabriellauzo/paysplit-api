# PaySplit API

Backend for a salary-splitting fintech app. Salary arrives through a confirmed Paystack payment and is split by user-defined rules into wallets (internal) and beneficiaries (bank transfers). A double-entry ledger records every movement.

- **Live API:** https://paysplit-api-dovj.onrender.com (interactive docs at `/docs`). The free tier sleeps when idle, so the first request can take up to a minute.
- **OpenAPI file:** [`openapi.json`](openapi.json) in this repo
- **Tool choices:** [`TOOL_CHOICES.md`](TOOL_CHOICES.md)
- **Demo video:** see the Demo section below
- **Stack:** Python, FastAPI, SQLAlchemy, SQLite locally and Postgres (Neon) when deployed, Paystack and Dojah sandboxes, Mailtrap, pytest, Render

Demo

Demo video: coming soon. The 3 to 5 minute walkthrough is being finished and uploaded, and its link will be added to this section as soon as it is ready.

Link: to be added

The video will cover: signup and email verification, KYC with Dojah, a wallet and a split rule, a real Paystack test payment, the signed webhook that triggers the split, ledger balances and history, the receipt and CSV statement, notifications and the audit log, rate limiting, and the passing test suite.

Until then, every flow can be tried directly on the live API. See "Try it yourself" below.

## Try it yourself

All provider calls run in sandbox or test mode. No real money moves.

1. Open `/docs` on the live URL.
2. Use the demo account (test mode only): `demo@paysplit-test.com` / `password123`.
3. Click **Authorize** and paste the token from `POST /auth/login`.
4. Income is started by an admin: `POST /admin/pay-in` returns a Paystack checkout link. Pay with Paystack's test card (see Paystack's "Test payments" page). The signed webhook then runs the split.
5. Don't test `/webhooks/paystack` from `/docs`. It always answers `401 Invalid signature` unless Paystack signed the request.

New signups work too, but the email verification token is sent to a Mailtrap test inbox owned by the developer, so a demo account is the easiest way to explore.

## Run locally

```bash
git clone https://github.com/gabriellauzo/paysplit-api.git && cd paysplit-api
python -m venv venv
venv\Scripts\activate            # Mac/Linux: source venv/bin/activate
pip install -r requirements.txt
copy .env.example .env           # Mac/Linux: cp .env.example .env, then fill in the values
uvicorn main:app --reload        # http://127.0.0.1:8000/docs
pytest -q
```

### Environment variables

| Name | Purpose |
|---|---|
| `JWT_SECRET` | Signs login tokens (required) |
| `DATABASE_URL` | Unset means local SQLite. Deployed: Neon, as `postgresql+psycopg://...` |
| `PAYSTACK_SECRET_KEY` | Paystack test secret key. Also verifies webhook signatures |
| `DOJAH_APP_ID`, `DOJAH_SECRET_KEY` | Dojah sandbox credentials |
| `MAILTRAP_SMTP_USER`, `MAILTRAP_SMTP_PASSWORD` | Test-inbox email. Unset means emails are skipped |
| `ADMIN_EMAILS` | Comma-separated admin accounts (can start a test pay-in) |
| `LIMIT_VERIFIED_KOBO` | Per-payment limit for verified users (optional, default NGN 5,000,000) |
| `DEFAULT_COUNTRY` | Region router default, `NG` (optional) |

Secrets live only in `.env` locally and in Render's environment settings when deployed. They are never committed.

## How it works

**Auth.** Signup, login (JWT, 60 minutes), email verification, and password reset. Verification and reset tokens are single use and only their hash is stored. Reset never reveals whether an email exists.

**KYC.** `POST /kyc/verify` checks a NIN or BVN against the Dojah sandbox. One verified ID is enough. Unverified users cannot disburse at all. Verified users have a per-payment limit. Rules stay `draft` until KYC is approved, and a payment that arrives before approval is held, not split.

**Rules.** One rule per destination (enforced by the database), fixed or percentage, with a priority from 1 to 10. Percentages are stored as basis points (10000 = 100%) and can never total more than 100%.

**Income.** Money only counts when Paystack sends a signed `charge.success` webhook. The signature (HMAC-SHA512 of the raw body) is checked, and the payment reference is unique in the database, so a repeated event cannot create a second payment or split. There is no endpoint that lets a user create their own income. Calling `POST /webhooks/paystack` by hand (for example from `/docs`) returns `401 Invalid signature`. That is expected: only requests signed by Paystack with the secret key are accepted, which is what stops forged "money arrived" messages.

**Split engine.** Rules run in priority order. Percentages use the original income and round down. A rule that does not fit the remaining money is skipped, never part-paid, and the reason is stored. Whatever remains stays in the salary account. A split is `completed`, `partial`, `failed`, or `pending` while transfers are in flight.

**Ledger.** Integer kobo only, never floats. Every movement is a debit and a credit of equal size, and balances are always computed from the entries. A failure adds a reversal entry. Entries are never edited or deleted.

**Transfers.** The books are committed first: the money moves to an `in_transit` account and the transfer is stored as `pending` with its own reference. Only then is Paystack called, using that stored reference, so a retry can never pay twice. Paystack's `transfer.success` and `transfer.failed` webhooks, or `POST /admin/transfers/reconcile`, settle the result. A timeout stays `pending` instead of being guessed as a failure.

**Never double-run.** The split key is derived from the payment reference. The webhook and Run Now share one function, so the same payment can only produce one split. Run Now also finishes payments that were held (KYC or limit) or missed by a crash.

**Provider-agnostic design.** `providers.py` defines `PaymentProvider` and `VerificationProvider` interfaces with Paystack and Dojah as adapters, and a region router that picks the adapter by country. The split engine, ledger and transfer logic call the interfaces. Adding a country means writing one adapter class and one router line.

**Also built:** in-app notifications with a mark-as-read endpoint, a receipt per split (account numbers masked), a paginated and filterable ledger history, a CSV statement, an audit log of sensitive actions, in-memory rate limiting on login, signup, KYC, reset and Run Now, and a `/health` check.

## Endpoints

Open `/docs` for the full list with request and response shapes. Main groups: `/auth/*`, `/kyc/verify`, `/account/limits`, `/wallets`, `/beneficiaries`, `/split-rules`, `/splits/run-now`, `/splits/{id}/allocations`, `/splits/{id}/receipt`, `/ledger/balance`, `/ledger/history`, `/statements/csv`, `/payments`, `/transfers`, `/notifications`, `/audit-log`, `/webhooks/paystack`, `/admin/pay-in`, `/admin/transfers/reconcile`, `/health`.

## curl examples

```bash
BASE=https://paysplit-api-dovj.onrender.com

# 1. Sign up, then verify with the token from the email
curl -X POST $BASE/auth/signup -H "Content-Type: application/json" \
  -d '{"email":"you@example.com","password":"Password123"}'
curl -X POST $BASE/auth/verify-email -H "Content-Type: application/json" -d '{"token":"<token from the email>"}'

# 2. Log in and keep the token
TOKEN=$(curl -s -X POST $BASE/auth/login -H "Content-Type: application/json" \
  -d '{"email":"you@example.com","password":"Password123"}' | python -c "import sys,json;print(json.load(sys.stdin)['access_token'])")

# 3. KYC (Dojah sandbox test NIN)
curl -X POST $BASE/kyc/verify -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"id_type":"nin","id_number":"70123456789"}'

# 4. A wallet and a rule (20% = 2000 basis points)
curl -X POST $BASE/wallets -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"name":"Savings","category":"Savings"}'
curl -X POST $BASE/split-rules -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"name":"Save 20%","wallet_id":1,"method":"percentage","value":2000,"priority":1}'

# 5. Admin only: starts a real Paystack test payment. Open authorization_url and pay with a test card.
curl -X POST $BASE/admin/pay-in -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"user_id":1,"amount_kobo":1000000}'

# 6. Read the results
curl $BASE/payments -H "Authorization: Bearer $TOKEN"
curl $BASE/ledger/balance -H "Authorization: Bearer $TOKEN"
curl "$BASE/ledger/history?limit=10&offset=0" -H "Authorization: Bearer $TOKEN"
curl $BASE/splits/1/receipt -H "Authorization: Bearer $TOKEN"
curl $BASE/statements/csv -H "Authorization: Bearer $TOKEN" -o statement.csv
curl -X POST $BASE/splits/run-now -H "Authorization: Bearer $TOKEN"
```

All amounts are integer kobo (100 kobo = NGN 1).

## Tests

`pytest -q` runs 16 automated tests against a temporary SQLite database with no network calls. They cover the split engine (the NGN 100,000 and NGN 50,000 examples, percentages from the original income, skipped rules), idempotency, debits equal to credits, webhook signature checking and duplicate events, transfer success and failure handling, the payment limit with Run Now, login rate limiting, email verification and password reset, history, receipt and CSV.

## Known limitations

These are real gaps, listed so nothing is hidden.

1. **No dedicated collection account.** Paystack replied "Dedicated NUBAN is not available for your business" for this test account, so `POST /account/virtual` is implemented but could not be demonstrated. Income is started through `POST /admin/pay-in`, a real Paystack test payment that arrives through the same signed webhook and the same code path.
2. **Outgoing transfers were not completed live.** Paystack rejected the transfer with "You cannot initiate third party payouts as a starter business". Paystack's support pages list Transfers as unavailable to Starter Businesses ([Paystack business types](https://support.paystack.com/hc/en-us/articles/360009972759)). The failure path ran live: the transfer was marked `failed` with the reason, and the money returned to the salary account through a reversal entry. The success path was verified only by tests that send correctly signed `transfer.success` and `transfer.failed` events, not by a real Paystack transfer.
3. **Liveness is not implemented.** KYC checks NIN or BVN only. The brief asks for ID plus liveness, so this is a real gap. The KYC response says `"liveness": "not_implemented"`. The next step is a liveness adapter beside `dojah_client.py`, required before `approved`.
4. **No tiers beyond verified or unverified,** and no per-user expected-salary-date setting. A confirmed payment triggers the split, and Run Now handles held or missed payments.
5. **Rate limiting is in memory,** so it is per server instance and resets on restart. A shared store such as Redis would be needed to scale out.
6. **Tokens are not revoked on password reset;** they expire after 60 minutes. There are no refresh tokens or MFA.
7. **Not built:** PDF statements, notification preferences, structured JSON logging, a user data export, per-attempt transfer retry records, moving money from a wallet back to the salary account, a close-wallet flow for wallets with history (wallets with a rule or history cannot be deleted), and international KYC adapters.
8. **Emails go to a Mailtrap test inbox,** not to real addresses.
9. **Webhook parsing is not fully behind the provider interface.** Signature checking and the outgoing calls (collection account, pay-in, transfer status) go through `PaymentProvider`. But the `/webhooks/paystack` route itself reads Paystack's event names (`charge.success`, `transfer.success`, `transfer.failed`) and payload fields (the customer code, our metadata, and the amount in kobo). A second payment provider would need its own webhook route or a small event-normalising step.