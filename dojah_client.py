import os
import httpx
from dotenv import load_dotenv

load_dotenv()

# Dojah sandbox base URL
BASE_URL = "https://sandbox.dojah.io"


def _headers():
    # Dojah requires the secret key sent raw, with no 'Bearer' prefix
    return {
        "AppId": os.environ["DOJAH_APP_ID"],
        "Authorization": os.environ["DOJAH_SECRET_KEY"],
    }


def verify_nin(nin: str):
    """Verifies a NIN using Dojah's NIN lookup endpoint."""
    try:
        resp = httpx.get(
            f"{BASE_URL}/api/v1/kyc/nin",
            headers=_headers(),
            params={"nin": nin},
            timeout=20,
        )
        if resp.status_code == 200:
            return True, resp.json()
        return False, {"error": resp.text}
    except Exception as e:
        return False, {"error": str(e)}


def verify_bvn(bvn: str):
    """Verifies a BVN using Dojah's BVN full lookup endpoint."""
    try:
        resp = httpx.get(
            f"{BASE_URL}/api/v1/kyc/bvn/full",
            headers=_headers(),
            params={"bvn": bvn},
            timeout=20,
        )
        if resp.status_code == 200:
            return True, resp.json()
        return False, {"error": resp.text}
    except Exception as e:
        return False, {"error": str(e)}