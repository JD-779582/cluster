"""Card-code normalization and keyed digest used by the controller and importers."""
import base64
import hashlib
import hmac
import os
import secrets
import string


HASH_KEY = os.environ.get("LICENSE_HASH_KEY", "")
CARD_PREFIXES = {"activation": "CRE", "renewal": "REN"}
CARD_ALPHABET = string.ascii_uppercase + string.digits
if len(HASH_KEY) < 32:
    raise ValueError("LICENSE_HASH_KEY must be a stable secret with at least 32 characters")

_CARD_ENCRYPTION_KEY = base64.urlsafe_b64encode(
    hmac.new(HASH_KEY.encode(), b"nexoradar-license-code-encryption-v1", hashlib.sha256).digest()
)


def normalize(code):
    return code.strip()


def digest(code):
    normalized = normalize(code)
    return hmac.new(HASH_KEY.encode(), normalized.encode(), hashlib.sha256).hexdigest()


def encrypt(code):
    from cryptography.fernet import Fernet

    return Fernet(_CARD_ENCRYPTION_KEY).encrypt(normalize(code).encode()).decode("ascii")


def decrypt(ciphertext):
    if not ciphertext:
        return None
    try:
        from cryptography.fernet import Fernet, InvalidToken

        return Fernet(_CARD_ENCRYPTION_KEY).decrypt(ciphertext.encode("ascii")).decode("utf-8")
    except (InvalidToken, UnicodeError):
        return None


def prefix(code):
    return normalize(code).split("-", 1)[0]


def generate(kind, days):
    """Generate a typed code with uppercase alphanumeric random groups."""
    try:
        marker = CARD_PREFIXES[kind]
    except KeyError as error:
        raise ValueError("Unknown license kind") from error
    days = int(days)
    if not 1 <= days <= 3650:
        raise ValueError("Card duration must be between 1 and 3650 days")
    first_group = marker + str(days)
    first_group += "".join(
        secrets.choice(CARD_ALPHABET)
        for _ in range(7 - len(first_group))
    )
    groups = [first_group]
    groups.extend(
        "".join(secrets.choice(CARD_ALPHABET) for _ in range(4))
        for _ in range(3)
    )
    return "-".join(groups)
