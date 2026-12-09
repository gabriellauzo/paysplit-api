import hashlib
import hmac
import json

import pytest
from sqlalchemy import func

import email_client
import engine
import models
import paystack_client
import providers
import security


# ---------- helpers ----------

def make_user(db, email="ada@example.com", approved=True, nin=True, bvn=False):
    u = models.User(email=email, password_hash=security.hash_password("Password123"),
                    kyc_status="approved" if approved else "not_started",
                    email_verified=True, nin_verified=nin, bvn_verified=bvn)
    db.add(u)
    db.commit()
    return u


def add_wallet_rule(db, user, name, method, value, priority):
    w = models.Wallet(user_id=user.id, name=name, category=name)
    db.add(w)
    db.commit()
    db.add(models.SplitRule(user_id=user.id, name=name, wallet_id=w.id, method=method,
                            value=value, priority=priority, status="active"))
    db.commit()
    return w


def balance(db, user_id, account_type, account_id=None):
    def s(entry_type):
        q = db.query(func.coalesce(func.sum(models.LedgerEntry.amount_kobo), 0)).filter_by(
            user_id=user_id, account_type=account_type, entry_type=entry_type)
        if account_id is not None:
            q = q.filter_by(account_id=account_id)
        return q.scalar()
    return s("credit") - s("debit")


def signed_post(client, payload):
    raw = json.dumps(payload).encode()
    sig = hmac.new(b"sk_test_unit_secret", raw, hashlib.sha512).hexdigest()
    return client.post("/webhooks/paystack", content=raw,
                       headers={"x-paystack-signature": sig, "content-type": "application/json"})


def auth(user):
    return {"Authorization": f"Bearer {security.create_token(user.id)}"}


# ---------- split engine (the Lesson 2 examples) ----------

def test_100k_example_skips_savings_but_runs_brother(db):
    u = make_user(db)
    add_wallet_rule(db, u, "Rent", "fixed", 6_000_000, 1)
    add_wallet_rule(db, u, "Mother", "percentage", 3000, 2)
    add_wallet_rule(db, u, "Savings", "fixed", 2_000_000, 3)
    add_wallet_rule(db, u, "Brother", "percentage", 500, 4)
    split = engine.record_split(u.id, 10_000_000, "key-100k-001", db)
    allocs = {a.destination: a for a in db.query(models.Allocation).filter_by(split_id=split.id)}
    statuses = [a.status for a in sorted(allocs.values(), key=lambda a: a.id)]
    assert statuses == ["paid", "paid", "skipped", "paid"]
    assert split.status == "partial"
    assert balance(db, u.id, "salary") == 500_000     # NGN 5,000 stays in the salary account


def test_50k_example_percentage_uses_original_salary(db):
    u = make_user(db)
    add_wallet_rule(db, u, "A", "fixed", 3_000_000, 1)
    add_wallet_rule(db, u, "B", "fixed", 2_500_000, 2)
    add_wallet_rule(db, u, "C", "percentage", 2000, 3)
    split = engine.record_split(u.id, 5_000_000, "key-50k-0001", db)
    rows = db.query(models.Allocation).filter_by(split_id=split.id).order_by(models.Allocation.id).all()
    assert [r.status for r in rows] == ["paid", "skipped", "paid"]
    assert rows[1].reason == "insufficient_funds"
    assert rows[2].paid_kobo == 1_000_000             # 20% of the ORIGINAL 50,000
    assert split.status == "partial"
    assert balance(db, u.id, "salary") == 1_000_000


def test_same_idempotency_key_returns_same_split(db):
    u = make_user(db)
    add_wallet_rule(db, u, "Rent", "fixed", 1_000_000, 1)
    s1 = engine.record_split(u.id, 5_000_000, "key-repeat-1", db)
    s2 = engine.record_split(u.id, 5_000_000, "key-repeat-1", db)
    assert s1.id == s2.id
    assert db.query(models.Split).count() == 1
    assert balance(db, u.id, "wallet", 1) == 1_000_000   # paid once, not twice


def test_total_debits_equal_total_credits(db):
    u = make_user(db)
    add_wallet_rule(db, u, "Rent", "fixed", 1_000_000, 1)
    add_wallet_rule(db, u, "Save", "percentage", 2500, 2)
    engine.record_split(u.id, 7_777_777, "key-balance-1", db)
    debit = db.query(func.sum(models.LedgerEntry.amount_kobo)).filter_by(user_id=u.id, entry_type="debit").scalar()
    credit = db.query(func.sum(models.LedgerEntry.amount_kobo)).filter_by(user_id=u.id, entry_type="credit").scalar()
    assert debit == credit


# ---------- webhook ----------

def test_bad_signature_is_rejected(client):
    r = client.post("/webhooks/paystack", content=b'{"event":"charge.success"}',
                    headers={"x-paystack-signature": "wrong", "content-type": "application/json"})
    assert r.status_code == 401


def test_duplicate_charge_success_creates_one_split(client, db):
    u = make_user(db)
    add_wallet_rule(db, u, "Rent", "fixed", 3_000_000, 1)
    event = {"event": "charge.success", "data": {
        "reference": "psplit-abc123", "amount": 10_000_000, "currency": "NGN",
        "metadata": {"user_id": u.id}}}
    r1 = signed_post(client, event)
    r2 = signed_post(client, event)
    assert r1.json()["status"] == "processed"
    assert r2.json()["status"] == "duplicate"
    assert db.query(models.Split).count() == 1
    assert db.query(models.Payment).count() == 1


def test_unverified_user_payment_is_held(client, db):
    u = make_user(db, approved=False, nin=False)
    add_wallet_rule(db, u, "Rent", "fixed", 1_000_000, 1)
    event = {"event": "charge.success", "data": {
        "reference": "psplit-held01", "amount": 5_000_000, "currency": "NGN", "metadata": {"user_id": u.id}}}
    assert signed_post(client, event).json()["status"] == "held_kyc"
    assert db.query(models.Split).count() == 0


def test_transfer_success_webhook_settles_in_transit(client, db, monkeypatch):
    monkeypatch.setattr(paystack_client, "create_transfer_recipient", lambda *a, **k: {"recipient_code": "RCP_t"})
    monkeypatch.setattr(paystack_client, "initiate_transfer", lambda *a, **k: {"status": "pending"})
    u = make_user(db)
    b = models.Beneficiary(user_id=u.id, name="Mother", category="Family", bank_name="Zenith",
                           bank_code="057", account_number="1000000001")
    db.add(b)
    db.commit()
    db.add(models.SplitRule(user_id=u.id, name="Mum", beneficiary_id=b.id, method="fixed",
                            value=3_000_000, priority=1, status="active"))
    db.commit()
    split = engine.record_split(u.id, 10_000_000, "key-transfer-1", db)
    assert split.status == "pending"
    assert balance(db, u.id, "in_transit") == 3_000_000
    t = db.query(models.Transfer).one()

    r = signed_post(client, {"event": "transfer.success", "data": {"reference": t.reference}})
    assert r.json()["status"] == "settled"
    db.expire_all()
    assert balance(db, u.id, "in_transit") == 0
    assert db.get(models.Split, split.id).status == "completed"
    # a repeated event changes nothing
    assert signed_post(client, {"event": "transfer.success", "data": {"reference": t.reference}}).json()["status"] == "already_final"


def test_transfer_failed_webhook_reverses_to_salary(client, db, monkeypatch):
    monkeypatch.setattr(paystack_client, "create_transfer_recipient", lambda *a, **k: {"recipient_code": "RCP_t"})
    monkeypatch.setattr(paystack_client, "initiate_transfer", lambda *a, **k: {"status": "pending"})
    u = make_user(db)
    b = models.Beneficiary(user_id=u.id, name="Mother", category="Family", bank_name="Zenith",
                           bank_code="057", account_number="1000000001")
    db.add(b)
    db.commit()
    db.add(models.SplitRule(user_id=u.id, name="Mum", beneficiary_id=b.id, method="fixed",
                            value=3_000_000, priority=1, status="active"))
    db.commit()
    split = engine.record_split(u.id, 10_000_000, "key-transfer-2", db)
    t = db.query(models.Transfer).one()
    signed_post(client, {"event": "transfer.failed", "data": {"reference": t.reference}})
    db.expire_all()
    assert balance(db, u.id, "in_transit") == 0
    assert balance(db, u.id, "salary") == 10_000_000      # money came back by a reversal entry
    assert db.get(models.Split, split.id).status == "failed"


# ---------- limits and Run Now ----------

def test_payment_above_limit_is_held_then_released_by_run_now(client, db, monkeypatch):
    monkeypatch.setenv("LIMIT_VERIFIED_KOBO", "50000000")      # NGN 500,000 limit
    u = make_user(db)
    add_wallet_rule(db, u, "Rent", "fixed", 1_000_000, 1)
    event = {"event": "charge.success", "data": {
        "reference": "psplit-big001", "amount": 60_000_000, "currency": "NGN", "metadata": {"user_id": u.id}}}
    assert signed_post(client, event).json()["status"] == "held_limit"

    monkeypatch.setenv("LIMIT_VERIFIED_KOBO", "500000000")     # limit raised
    r = client.post("/splits/run-now", headers=auth(u))
    assert r.status_code == 200
    assert r.json()["processed"] == [{"reference": "psplit-big001", "outcome": "processed"}]
    # Running again does nothing: no double split
    assert client.post("/splits/run-now", headers=auth(u)).json()["processed"] == []
    assert db.query(models.Split).count() == 1

# ---------- auth extras ----------

def test_login_is_rate_limited(client):
    for _ in range(10):
        assert client.post("/auth/login", json={"email": "x@example.com", "password": "wrongpass1"}).status_code == 401
    assert client.post("/auth/login", json={"email": "x@example.com", "password": "wrongpass1"}).status_code == 429


def test_verify_email_and_reset_password(client, monkeypatch):
    sent = []

    def fake_send(to_email, subject, text):
        sent.append(text)
        return True
    monkeypatch.setattr(email_client, "send_email", fake_send)

    assert client.post("/auth/signup", json={"email": "new@example.com", "password": "Password123"}).status_code == 201
    token = sent[0].split("TOKEN:")[1].split()[0]
    login = client.post("/auth/login", json={"email": "new@example.com", "password": "Password123"}).json()
    headers = {"Authorization": f"Bearer {login['access_token']}"}
    assert client.get("/account/limits", headers=headers).json()["email_verified"] is False
    assert client.post("/auth/verify-email", json={"token": token}).status_code == 200
    assert client.get("/account/limits", headers=headers).json()["email_verified"] is True
    assert client.post("/auth/verify-email", json={"token": token}).status_code == 400   # single use

    client.post("/auth/forgot-password", json={"email": "new@example.com"})
    reset_token = sent[-1].split("TOKEN:")[1].split()[0]
    assert client.post("/auth/reset-password", json={"token": reset_token, "new_password": "NewPassword456"}).status_code == 200
    assert client.post("/auth/login", json={"email": "new@example.com", "password": "Password123"}).status_code == 401
    assert client.post("/auth/login", json={"email": "new@example.com", "password": "NewPassword456"}).status_code == 200
    assert client.post("/auth/reset-password", json={"token": reset_token, "new_password": "Another789"}).status_code == 400


# ---------- history, receipt, statement ----------

def test_history_receipt_and_csv(client, db):
    u = make_user(db)
    add_wallet_rule(db, u, "Rent", "fixed", 1_000_000, 1)
    split = engine.record_split(u.id, 5_000_000, "key-history-1", db)
    page = client.get("/ledger/history?limit=2&offset=0", headers=auth(u)).json()
    assert page["total"] == 4 and len(page["items"]) == 2
    receipt = client.get(f"/splits/{split.id}/receipt", headers=auth(u)).json()
    assert receipt["remaining_in_salary_kobo"] == 4_000_000
    csv_resp = client.get("/statements/csv", headers=auth(u))
    assert csv_resp.headers["content-type"].startswith("text/csv")
    assert csv_resp.text.splitlines()[0].startswith("date_utc,reference")
    assert len(csv_resp.text.strip().splitlines()) == 5   # header + 4 entries


# ---------- notifications and provider router ----------

def test_notification_created_after_split(client, db):
    u = make_user(db)
    add_wallet_rule(db, u, "Rent", "fixed", 1_000_000, 1)
    event = {"event": "charge.success", "data": {
        "reference": "psplit-notif01", "amount": 5_000_000, "currency": "NGN", "metadata": {"user_id": u.id}}}
    assert signed_post(client, event).json()["status"] == "processed"
    page = client.get("/notifications", headers=auth(u)).json()
    assert page["total"] >= 1
    assert any(n["kind"] == "split_executed" for n in page["items"])
    first = page["items"][0]["id"]
    assert client.post(f"/notifications/{first}/read", headers=auth(u)).json()["read"] is True


def test_region_router_uses_adapters_and_rejects_unknown_country():
    assert isinstance(providers.get_payment_provider("NG"), providers.PaymentProvider)
    assert isinstance(providers.get_verification_provider("NG"), providers.VerificationProvider)
    with pytest.raises(providers.UnsupportedRegion):
        providers.get_payment_provider("US")


def test_manual_income_endpoint_no_longer_exists(client, db):
    u = make_user(db)
    r = client.post("/splits/execute", headers=auth(u), json={"income_kobo": 100, "idempotency_key": "abcdefgh"})
    assert r.status_code in (404, 405)