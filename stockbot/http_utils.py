"""Cross-platform HTTP & SSL helpers (with macOS CA certificate support).

Python.org macOS installers sometimes ship without a configured OpenSSL root
CA bundle until ``Install Certificates.command`` is executed. This module
builds an :class:`ssl.SSLContext` that gracefully locates valid CA roots across
macOS (``certifi``, ``SSL_CERT_FILE``, ``/etc/ssl/cert.pem``) and standard
Linux/Windows environments so ``urllib.request`` calls succeed reliably.
"""
from __future__ import annotations

import os
import ssl
import sys
import urllib.request
from functools import lru_cache
from typing import Any, Optional


def default_user_agent(suffix: str = "") -> str:
    """Return a platform-appropriate desktop browser User-Agent string."""
    if sys.platform == "darwin":
        platform_part = "Macintosh; Intel Mac OS X 10_15_7"
    elif sys.platform.startswith("linux"):
        platform_part = "X11; Linux x86_64"
    else:
        platform_part = "Windows NT 10.0; Win64; x64"

    base = (
        f"Mozilla/5.0 ({platform_part}) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    )
    return f"{base} {suffix}".strip() if suffix else base


def resolve_ca_bundle() -> Optional[str]:
    """Return a readable CA bundle path if one needs to be specified explicitly."""
    env_file = os.getenv("SSL_CERT_FILE", "").strip()
    if env_file and os.path.isfile(env_file):
        return env_file

    default_paths = ssl.get_default_verify_paths()
    if default_paths.cafile and os.path.isfile(default_paths.cafile):
        return default_paths.cafile

    try:
        import certifi

        ca_path = certifi.where()
        if ca_path and os.path.isfile(ca_path):
            return ca_path
    except ImportError:
        pass

    if sys.platform == "darwin":
        for mac_ca in (
            "/etc/ssl/cert.pem",
            "/opt/homebrew/etc/openssl@3/cert.pem",
            "/usr/local/etc/openssl@3/cert.pem",
        ):
            if os.path.isfile(mac_ca):
                return mac_ca

    return None


@lru_cache(maxsize=1)
def get_ssl_context() -> ssl.SSLContext:
    """Return a cached SSLContext configured with a valid CA bundle on macOS."""
    cafile = resolve_ca_bundle()
    if cafile:
        return ssl.create_default_context(cafile=cafile)
    return ssl.create_default_context()


def urlopen(req: Any, timeout: float = 15.0):
    """Open an HTTP/HTTPS request with macOS-safe SSL certificate verification."""
    url = req.full_url if isinstance(req, urllib.request.Request) else str(req)
    if url.lower().startswith("https://"):
        return urllib.request.urlopen(req, timeout=timeout, context=get_ssl_context())
    return urllib.request.urlopen(req, timeout=timeout)
