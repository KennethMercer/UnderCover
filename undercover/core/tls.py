"""TLS for UnderCover's own HTTPS fetches through urllib: the system's trusted roots plus certifi's bundle when it's
installed. Some Windows PCs lack a root a site's chain needs in the store Python reads (GitHub's Sectigo Root E46, 2026-12:
"unable to get issuer certificate"), while Windows' own programs fetch it on demand. certifi carries it. Verification is
never turned off: a certificate is checked against the roots and the host name, as Python's default context does.

Standard library only (and certifi when present), so the installer's build scripts load this file by its path without
importing the app (installer/downloads.py, installer/pin_hashes.py). `requests` uses certifi on its own.
"""
from __future__ import annotations

import ssl
import urllib.request
from functools import lru_cache


@lru_cache(maxsize=1)
def context() -> ssl.SSLContext:
    """The system's roots, then certifi's added to them. Made once; one context is safe to share between threads."""
    ctx = ssl.create_default_context()   # (CERT_REQUIRED and the host name checked, the system's roots loaded)
    try:
        import certifi
        ctx.load_verify_locations(cafile=certifi.where())
    except (ImportError, OSError, ssl.SSLError):   # (no certifi, or its file unreadable: the system's roots alone)
        pass
    return ctx


def urlopen(req, timeout: float = 60):
    """urllib.request.urlopen with this context (a plain http:// address ignores it)."""
    return urllib.request.urlopen(req, timeout=timeout, context=context())


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **kw):   # noqa: D102 - None: the 3xx comes back as an HTTPError
        return None


def urlopen_with(req, redirects: type, timeout: float = 60):
    """As urlopen, with redirects judged by `redirects` (an HTTPRedirectHandler subclass that raises for one it won't
    follow): for a fetch that may follow some redirects only (core/update.py: GitHub's own release hosts)."""
    opener = urllib.request.build_opener(redirects, urllib.request.HTTPSHandler(context=context()))
    return opener.open(req, timeout=timeout)


def urlopen_direct(req, timeout: float = 60):
    """As urlopen, and a redirect is an error: for a request that must be answered by the host it names (one that
    carries a secret, or whose answer is trusted because of who gave it)."""
    opener = urllib.request.build_opener(_NoRedirect, urllib.request.HTTPSHandler(context=context()))
    return opener.open(req, timeout=timeout)
