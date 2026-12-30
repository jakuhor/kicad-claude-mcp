"""TLS on a computer whose antivirus scans HTTPS (Avast and similar).

Such a scanner re-signs every connection with its own root, which is in the
operating system's certificate store but not in httpx's list, and sets
`SSLKEYLOGFILE`. With that variable set, whatever file it names, the OpenSSL of
uv's Windows Python aborts the whole process (`no OPENSSL_Applink`) when the
first TLS context is created: no `except` can catch it, so the variable has to
go before that.
"""

from __future__ import annotations

import os
import ssl
from functools import lru_cache

import httpx


def drop_keylog() -> str:
    """Unset `SSLKEYLOGFILE` (TLS keys for a debugger; no use to a server that
    sends API credentials). Returns what it was."""
    return os.environ.pop("SSLKEYLOGFILE", "")


@lru_cache(maxsize=1)
def ssl_context() -> ssl.SSLContext:
    """The one verifying context every httpx call uses: httpx's own roots
    plus the operating system's."""
    drop_keylog()
    ctx = httpx.create_ssl_context()
    ctx.load_default_certs()
    return ctx
