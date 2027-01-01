"""Short-lived browser playback grants for a single narration URL."""

import hmac
import re
from secrets import token_bytes
from time import time


COOKIE_NAME = "anki-narration-play"
GRANT_SECONDS = 2 * 60 * 60
_key = token_bytes(32)
_format = re.compile(r"([0-9]{1,12})\.([0-9a-f]{64})")


def _signature(path: str, expiration: str) -> str:
    return hmac.digest(_key, f"{expiration}\n{path}".encode(), "sha256").hex()


def issue_grant(path: str) -> str:
    expiration = str(int(time()) + GRANT_SECONDS)
    return f"{expiration}.{_signature(path, expiration)}"


def permits_playback(path: str, grant: str) -> bool:
    match = _format.fullmatch(grant)
    if not match:
        return False
    expiration, signature = match.groups()
    return int(expiration) > int(time()) and hmac.compare_digest(signature, _signature(path, expiration))
