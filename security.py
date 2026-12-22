"""Security helpers: secret encryption at rest + SSRF-safe outbound HTTP.

Tenant secrets (WaGate tokens, NVIDIA keys, tool auth headers) are encrypted
with Fernet before they are stored in the tenant state.  Every outbound call to
a tenant-supplied URL goes through :func:`validate_url`, which only allows
public HTTPS endpoints (no loopback / private / link-local addresses) and
re-checks every redirect target.
"""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import os
import socket
from typing import Any, Dict, Optional, Tuple
from urllib.parse import urljoin, urlparse

import requests

try:  # pragma: no cover - import guard for minimal installs
    from cryptography.fernet import Fernet, InvalidToken
except Exception:  # pragma: no cover
    Fernet = None  # type: ignore
    InvalidToken = Exception  # type: ignore


class UnsafeURLError(ValueError):
    """Raised when a tenant supplied URL is not safe to call."""


# ---------------------------------------------------------------------------
# Secrets / Fernet
# ---------------------------------------------------------------------------

def _fernet() -> "Fernet":
    if Fernet is None:
        raise RuntimeError("cryptography is required to encrypt tenant secrets")
    raw = os.environ.get("APP_SECRET_KEY") or os.environ.get("SECRET_KEY") or "dev-insecure-change-me"
    # Accept a ready-to-use Fernet key, otherwise derive a stable 32 byte key.
    try:
        key = raw.encode("utf-8")
        return Fernet(key)
    except Exception:
        digest = hashlib.sha256(raw.encode("utf-8")).digest()
        return Fernet(base64.urlsafe_b64encode(digest))


def encrypt_secret(value: Any) -> str:
    text = str(value or "")
    if not text:
        return ""
    if text.startswith("enc:"):
        return text
    try:
        token = _fernet().encrypt(text.encode("utf-8")).decode("ascii")
        return "enc:" + token
    except Exception:
        # Never fall back to plaintext silently for a configured install; only
        # reach here when cryptography is missing in a minimal local setup.
        return ""


def decrypt_secret(value: Any) -> str:
    text = str(value or "")
    if not text:
        return ""
    if not text.startswith("enc:"):
        return text  # legacy plaintext
    try:
        return _fernet().decrypt(text[4:].encode("ascii")).decode("utf-8")
    except (InvalidToken, Exception):
        return ""


def has_secret(encrypted: Any) -> bool:
    value = str(encrypted or "")
    return bool(value) and (not value.startswith("enc:") or bool(decrypt_secret(value)))


# ---------------------------------------------------------------------------
# SSRF protection
# ---------------------------------------------------------------------------

def _is_blocked_ip(ip_text: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_text)
    except ValueError:
        return True
    return bool(
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or (getattr(ip, "is_site_local", False))
    )


def _allow_private_for_tests() -> bool:
    return os.environ.get("ALLOW_PRIVATE_FETCH_FOR_TESTS", "").strip().lower() in ("1", "true", "yes")


def validate_url(url: str, *, allow_http: bool = False) -> str:
    """Return ``url`` when it is a public HTTPS URL, else raise UnsafeURLError."""
    value = str(url or "").strip()
    if not value:
        raise UnsafeURLError("URL is required")
    parsed = urlparse(value)
    scheme = (parsed.scheme or "").lower()
    test_mode = _allow_private_for_tests()
    if scheme != "https" and not (scheme == "http" and (allow_http or test_mode)):
        raise UnsafeURLError("Only https URLs are allowed")
    host = parsed.hostname
    if not host:
        raise UnsafeURLError("URL host is missing")
    if parsed.username or parsed.password:
        raise UnsafeURLError("Credentials in URLs are not allowed")
    if test_mode:
        return value
    # IP literals never need DNS lookup and must always be classified directly.
    try:
        literal_ip = str(ipaddress.ip_address(host.strip("[]")))
    except ValueError:
        literal_ip = ""
    if literal_ip:
        if _is_blocked_ip(literal_ip):
            raise UnsafeURLError("Private, loopback or link-local addresses are not allowed")
        return value
    try:
        port = parsed.port or (443 if scheme == "https" else 80)
    except ValueError:
        raise UnsafeURLError("Invalid URL port")
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise UnsafeURLError(f"Could not resolve host: {exc}")
    if not infos:
        raise UnsafeURLError("Host did not resolve")
    for info in infos:
        sockaddr = info[4] if len(info) > 4 else None
        if not sockaddr:
            raise UnsafeURLError("Host did not resolve")
        if _is_blocked_ip(str(sockaddr[0])):
            raise UnsafeURLError("Private, loopback or link-local addresses are not allowed")
    return value


def safe_request(
    method: str,
    url: str,
    *,
    headers: Optional[Dict[str, str]] = None,
    params: Optional[Dict[str, Any]] = None,
    json_body: Any = None,
    data: Any = None,
    timeout: float = 15.0,
    max_bytes: int = 2 * 1024 * 1024,
    max_redirects: int = 5,
) -> Tuple[int, Dict[str, str], bytes]:
    """Perform an HTTP request without ever following an unsafe redirect."""
    current = validate_url(url)
    method_up = (method or "GET").upper()
    for _ in range(max_redirects + 1):
        response = requests.request(
            method_up,
            current,
            headers=headers or {},
            params=params,
            json=json_body,
            data=data,
            timeout=timeout,
            allow_redirects=False,
            stream=True,
        )
        status = int(getattr(response, "status_code", 0) or 0)
        if status in (301, 302, 303, 307, 308):
            location = ""
            try:
                location = response.headers.get("Location") or response.headers.get("location") or ""
            except Exception:
                location = ""
            try:
                response.close()
            except Exception:
                pass
            if not location:
                raise UnsafeURLError("Redirect without a location")
            target = urljoin(current, location)
            current = validate_url(target)
            if status == 303:
                method_up = "GET"
            continue
        chunks = []
        total = 0
        try:
            for chunk in response.iter_content(65536):
                if not chunk:
                    continue
                total += len(chunk)
                if total > max_bytes:
                    chunks.append(chunk[: max(0, max_bytes - (total - len(chunk)))])
                    break
                chunks.append(chunk)
        except Exception:
            chunks = [getattr(response, "content", b"") or b""]
        body = b"".join(chunks)
        resp_headers = {}
        try:
            resp_headers = {str(k): str(v) for k, v in response.headers.items()}
        except Exception:
            pass
        return status, resp_headers, body
    raise UnsafeURLError("Too many redirects")
