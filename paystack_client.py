import os
import httpx
from dotenv import load_dotenv

load_dotenv()

BASE_URL = "https://api.paystack.co"


class PaystackError(Exception):
    """
    Raised when Paystack cannot be reached or rejects a request.
    definite=True  : Paystack answered and rejected the request (safe to treat as failed).
    definite=False : we do not know what happened (timeout, server error): reconcile first.
    """
    def __init__(self, message: str, definite: bool = False):
        super().__init__(message)
        self.definite = definite


def _headers() -> dict:
    key = os.environ.get("PAYSTACK_SECRET_KEY")
    if not key:
        raise PaystackError("PAYSTACK_SECRET_KEY is not set", definite=True)
    return {"Authorization": f"Bearer {key}"}


def _request(method: str, path: str, json: dict | None = None) -> dict:
    try:
        resp = httpx.request(method, f"{BASE_URL}{path}", headers=_headers(), json=json, timeout=20)
    except httpx.HTTPError as exc:
        raise PaystackError(f"Could not reach Paystack ({exc.__class__.__name__})", definite=False)
    try:
        body = resp.json()
    except ValueError:
        raise PaystackError(f"Unexpected response from Paystack (status {resp.status_code})", definite=False)
    if resp.status_code >= 400 or not body.get("status"):
        # 4xx means Paystack rejected it; 5xx means we cannot be sure what happened
        definite = resp.status_code < 500
        raise PaystackError(body.get("message", "Paystack request failed"), definite=definite)
    return body.get("data") or {}


def get_or_create_customer(email: str, first_name: str, last_name: str, phone: str) -> str:
    """Returns the Paystack customer_code for this email."""
    try:
        data = _request("POST", "/customer", {
            "email": email, "first_name": first_name, "last_name": last_name, "phone": phone,
        })
        return data["customer_code"]
    except (PaystackError, KeyError):
        # The customer may already exist, so try fetching by email
        data = _request("GET", f"/customer/{email}")
        return data["customer_code"]


def create_dedicated_account(customer_code: str) -> dict:
    """Creates a dedicated virtual account. In test mode the bank must be test-bank."""
    preferred_bank = os.environ.get("PAYSTACK_PREFERRED_BANK", "test-bank")
    return _request("POST", "/dedicated_account", {
        "customer": customer_code, "preferred_bank": preferred_bank,
    })


def initialize_transaction(email: str, amount_kobo: int, reference: str, metadata: dict) -> dict:
    """
    Starts a real Paystack test-mode payment. Returns data containing authorization_url.
    When it is paid, Paystack sends a signed charge.success webhook.
    """
    return _request("POST", "/transaction/initialize", {
        "email": email,
        "amount": amount_kobo,        # Paystack expects kobo
        "currency": "NGN",
        "reference": reference,
        "metadata": metadata,
    })


def create_transfer_recipient(name: str, account_number: str, bank_code: str) -> dict:
    """Creates a Paystack recipient. Returns data containing recipient_code."""
    return _request("POST", "/transferrecipient", {
        "type": "nuban",
        "name": name,
        "account_number": account_number,
        "bank_code": bank_code,
        "currency": "NGN",
    })


def initiate_transfer(amount_kobo: int, recipient_code: str, reference: str, reason: str) -> dict:
    """Sends money. Retrying with the SAME reference never pays twice."""
    return _request("POST", "/transfer", {
        "source": "balance",
        "amount": amount_kobo,
        "recipient": recipient_code,
        "reference": reference,
        "reason": reason,
        "currency": "NGN",
    })


def verify_transfer(reference: str) -> dict:
    """Asks Paystack for the true status of a transfer. Used to reconcile."""
    return _request("GET", f"/transfer/verify/{reference}")