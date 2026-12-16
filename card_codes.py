"""Card-code normalization and keyed digest used by the controller and importers."""
import hashlib
import hmac
import os


HASH_KEY = os.environ.get("LICENSE_HASH_KEY", "")
if len(HASH_KEY) < 32:
    raise ValueError("LICENSE_HASH_KEY must be a stable secret with at least 32 characters")


def normalize(code):
    return code.strip()


def digest(code):
    normalized = normalize(code)
    return hmac.new(HASH_KEY.encode(), normalized.encode(), hashlib.sha256).hexdigest()


def prefix(code):
    return normalize(code)[:8]
