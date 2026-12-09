"""Provider ports and adapters (Project Scope, Appendix B).

The split engine, ledger and transfer logic talk ONLY to the two interfaces below.
Paystack and Dojah are adapters behind them, and a small region router picks the adapter.
To support another country: write a new adapter class and add one line to the router.
"""
import hashlib
import hmac
import os
from abc import ABC, abstractmethod

import dojah_client
import paystack_client


class ProviderError(Exception):
    """definite=True: the provider answered and rejected the request (safe to treat as failed).
    definite=False: we do not know what happened (timeout, server error): reconcile first."""
    def __init__(self, message: str, definite: bool = False):
        super().__init__(message)
        self.definite = definite


class UnsupportedRegion(Exception):
    pass


# ---------- Ports ----------

class PaymentProvider(ABC):
    @abstractmethod
    def create_collection_account(self, email: str, first_name: str, last_name: str, phone: str) -> dict:
        """Returns: customer_code, account_number, account_name, bank_name"""

    @abstractmethod
    def start_pay_in(self, email: str, amount_kobo: int, reference: str, metadata: dict) -> dict:
        """Returns: authorization_url. Money counts only when the provider's signed webhook arrives."""

    @abstractmethod
    def send_transfer(self, *, name: str, account_number: str, bank_code: str,
                      amount_kobo: int, reference: str, reason: str) -> dict:
        """Returns: status (success, failed, reversed, or pending). Same reference never pays twice."""

    @abstractmethod
    def get_transfer_status(self, reference: str) -> str:
        """The provider's record of truth for one transfer. Raises ProviderError."""

    @abstractmethod
    def verify_webhook(self, raw_body: bytes, headers) -> bool:
        """True only if the webhook really came from the provider."""


class VerificationProvider(ABC):
    @abstractmethod
    def verify_identity(self, id_type: str, id_number: str) -> tuple[bool, dict]:
        """Returns (verified, provider_data)."""

    @abstractmethod
    def check_liveness(self, *args, **kwargs):
        """Liveness / selfie check."""


# ---------- Nigeria adapters ----------

class PaystackProvider(PaymentProvider):
    def create_collection_account(self, email, first_name, last_name, phone):
        try:
            customer_code = paystack_client.get_or_create_customer(email, first_name, last_name, phone)
            data = paystack_client.create_dedicated_account(customer_code)
        except paystack_client.PaystackError as exc:
            raise ProviderError(str(exc), exc.definite)
        return {
            "customer_code": customer_code,
            "account_number": data.get("account_number"),
            "account_name": data.get("account_name"),
            "bank_name": (data.get("bank") or {}).get("name"),
        }

    def start_pay_in(self, email, amount_kobo, reference, metadata):
        try:
            data = paystack_client.initialize_transaction(email, amount_kobo, reference, metadata)
        except paystack_client.PaystackError as exc:
            raise ProviderError(str(exc), exc.definite)
        return {"authorization_url": data.get("authorization_url")}

    def send_transfer(self, *, name, account_number, bank_code, amount_kobo, reference, reason):
        try:
            rec = paystack_client.create_transfer_recipient(name, account_number, bank_code)
            recipient_code = rec.get("recipient_code")
            if not recipient_code:
                raise ProviderError("no_recipient_code", definite=True)
            data = paystack_client.initiate_transfer(amount_kobo, recipient_code, reference, reason)
        except paystack_client.PaystackError as exc:
            raise ProviderError(str(exc), exc.definite)
        return {"status": (data.get("status") or "").lower()}

    def get_transfer_status(self, reference):
        try:
            data = paystack_client.verify_transfer(reference)
        except paystack_client.PaystackError as exc:
            raise ProviderError(str(exc), exc.definite)
        return (data.get("status") or "").lower()

    def verify_webhook(self, raw_body, headers):
        """Paystack signs the RAW body with HMAC-SHA512 using the secret key."""
        secret = os.environ.get("PAYSTACK_SECRET_KEY", "")
        signature = headers.get("x-paystack-signature")

        # TEMP DEBUG — remove after fixing
        print(f"[WEBHOOK DEBUG] secret_len={len(secret)} secret_start={secret[:12] if secret else 'MISSING'}")
        print(f"[WEBHOOK DEBUG] signature_start={signature[:20] if signature else 'MISSING'}")
        print(f"[WEBHOOK DEBUG] raw_body_len={len(raw_body)}")
        print(f"[WEBHOOK DEBUG] raw_body_preview={raw_body[:100]}")

        if not secret or not signature:
            print("[WEBHOOK DEBUG] FAIL: secret or signature missing")
            return False

        expected = hmac.new(secret.encode(), raw_body, hashlib.sha512).hexdigest()
        match = hmac.compare_digest(expected, signature)
        print(f"[WEBHOOK DEBUG] expected_start={expected[:20]} match={match}")
        return match


class DojahProvider(VerificationProvider):
    def verify_identity(self, id_type, id_number):
        if id_type == "nin":
            return dojah_client.verify_nin(id_number)
        return dojah_client.verify_bvn(id_number)

    def check_liveness(self, *args, **kwargs):
        raise NotImplementedError("Liveness check is not implemented yet")


# ---------- Region router ----------

def _country(country: str | None) -> str:
    return (country or os.getenv("DEFAULT_COUNTRY", "NG")).upper()


def get_payment_provider(country: str | None = None) -> PaymentProvider:
    if _country(country) == "NG":
        return PaystackProvider()
    raise UnsupportedRegion("No payment provider is configured for this country yet")


def get_verification_provider(country: str | None = None) -> VerificationProvider:
    if _country(country) == "NG":
        return DojahProvider()
    raise UnsupportedRegion("No verification provider is configured for this country yet")