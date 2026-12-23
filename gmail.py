"""Google Gmail OAuth + Gmail API tools.

The app acts as a confidential OAuth client for Google: the tenant owner
consents once, and refresh tokens are stored Fernet-encrypted in PostgreSQL
(see ``gmail_store.py``).  This module never returns tokens or client secrets
to callers.

Required Google Cloud configuration:
  * OAuth client type: Web application
  * Authorized redirect URI:
      <PUBLIC_BASE_URL>/api/tenant/google/gmail/callback
  * Scopes: gmail.messages.readonly, gmail.drafts.readonly, gmail.send, openid, email, profile
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import secrets
import time
from email.message import EmailMessage
from email.utils import formatdate, getaddresses, make_msgid
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlencode

import security

try:
    import gmail_store
except Exception:  # pragma: no cover - store is a local module
    gmail_store = None  # type: ignore


logger = logging.getLogger("dam.gmail")

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_REVOKE_URL = "https://oauth2.googleapis.com/revoke"
GOOGLE_USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"
GMAIL_API_BASE = "https://gmail.googleapis.com/gmail/v1"

SCOPES = (
    "https://www.googleapis.com/auth/gmail.messages.readonly",
    "https://www.googleapis.com/auth/gmail.drafts.readonly",
    "https://www.googleapis.com/auth/gmail.send",
    "openid",
    "email",
    "profile",
)

MAX_RESULTS = 50
MAX_MESSAGE_CHARS = 200000
MAX_THREAD_MESSAGES = 100

_TOOL_TIMEOUT = 20.0


class GmailError(Exception):
    def __init__(self, code: str, message: str, *, status: Optional[int] = None,
                 retryable: bool = False):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.retryable = retryable


def _credentials(tenant: Optional[Dict[str, Any]] = None) -> Tuple[str, str]:
    client_id = (os.environ.get("GOOGLE_CLIENT_ID") or "").strip()
    client_secret = (os.environ.get("GOOGLE_CLIENT_SECRET") or "").strip()
    if not client_id:
        tenant = tenant or {}
        whatsapp = tenant.get("whatsapp") or {}
        client_id = str(tenant.get("googleClientId") or whatsapp.get("googleClientId") or "").strip()
    if not client_secret:
        tenant = tenant or {}
        whatsapp = tenant.get("whatsapp") or {}
        raw = str(tenant.get("googleClientSecret") or whatsapp.get("googleClientSecret") or "")
        client_secret = security.decrypt_secret(raw)
    return client_id, client_secret


def _is_configured(tenant: Optional[Dict[str, Any]] = None) -> bool:
    client_id, _ = _credentials(tenant)
    return bool(client_id)


def _redirect_uri() -> str:
    configured = (security.os.environ.get("PUBLIC_BASE_URL") or "").strip().rstrip("/")
    if not configured:
        configured = "https://dam-whatsapp-agent.vercel.app"
    return configured + "/api/tenant/google/gmail/callback"


def _pkce_pair() -> Tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return verifier, challenge


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64url_decode(value: str) -> bytes:
    padding = "=" * (-len(str(value)) % 4)
    return base64.urlsafe_b64decode(str(value) + padding)


def _post_form(url: str, data: Dict[str, str], *, timeout: float = _TOOL_TIMEOUT) -> Dict[str, Any]:
    try:
        status, _headers, body = security.safe_request(
            "POST", url, data=data, timeout=timeout, max_bytes=512 * 1024,
        )
    except security.UnsafeURLError as exc:
        raise GmailError("invalid_upstream", str(exc)) from exc
    text = body.decode("utf-8", errors="replace") if isinstance(body, bytes) else str(body or "")
    try:
        parsed = json.loads(text) if text.strip() else {}
    except Exception:
        parsed = {}
    if status not in (200, 201):
        error = str(parsed.get("error") or f"HTTP {status}") if isinstance(parsed, dict) else f"HTTP {status}"
        description = str(parsed.get("error_description") or "") if isinstance(parsed, dict) else ""
        message = f"{error}" + (f": {description}" if description else "")
        raise GmailError("oauth_token_error", message, status=status, retryable=(status == 429 or status >= 500))
    if not isinstance(parsed, dict) or not parsed.get("access_token"):
        raise GmailError("oauth_token_error", "Token endpoint did not return an access token")
    return parsed


def authorization_url(state: str, code_challenge: str, redirect_uri: str, *,
                      scopes: Iterable[str] = SCOPES, login_hint: str = "") -> str:
    params = {
        "client_id": _credentials()[0],
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(str(s) for s in scopes),
        "access_type": "offline",
        "prompt": "select_account",
        "include_granted_scopes": "true",
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "state": state,
    }
    if login_hint:
        params["login_hint"] = login_hint
    return GOOGLE_AUTH_URL + "?" + urlencode(params)


def exchange_code(code: str, code_verifier: str, redirect_uri: str,
                  tenant: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    client_id, client_secret = _credentials(tenant)
    if not client_id or not client_secret:
        raise GmailError("not_configured", "GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET must be set")
    data = {
        "client_id": client_id,
        "client_secret": client_secret,
        "code": code,
        "grant_type": "authorization_code",
        "redirect_uri": redirect_uri,
        "code_verifier": code_verifier,
    }
    return _post_form(GOOGLE_TOKEN_URL, data)


def refresh_tokens(refresh_token: str,
                  tenant: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    client_id, client_secret = _credentials(tenant)
    if not client_id or not client_secret:
        raise GmailError("not_configured", "GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET must be set")
    data = {
        "client_id": client_id,
        "client_secret": client_secret,
        "refresh_token": refresh_token,
        "grant_type": "refresh_token",
    }
    return _post_form(GOOGLE_TOKEN_URL, data)


def _userinfo(access_token: str) -> Dict[str, Any]:
    try:
        status, _headers, body = security.safe_request(
            "GET", GOOGLE_USERINFO_URL,
            headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
            timeout=_TOOL_TIMEOUT, max_bytes=512 * 1024,
        )
    except security.UnsafeURLError as exc:
        raise GmailError("invalid_upstream", str(exc)) from exc
    text = body.decode("utf-8", errors="replace") if isinstance(body, bytes) else str(body or "")
    try:
        parsed = json.loads(text) if text.strip() else {}
    except Exception as exc:
        raise GmailError("userinfo_error", "Could not parse the Google userinfo response") from exc
    if status != 200 or not isinstance(parsed, dict):
        message = str(parsed.get("error_description") or parsed.get("error") or f"HTTP {status}") if isinstance(parsed, dict) else f"HTTP {status}"
        raise GmailError("userinfo_error", message, status=status)
    return parsed


def _save_token_record(uid: str, record: Optional[Dict[str, Any]], token_data: Dict[str, Any],
                       email: str, account_key: str) -> Dict[str, Any]:
    access_token = str(token_data.get("access_token") or "")
    refresh_token = str(token_data.get("refresh_token") or "")
    if not access_token:
        raise GmailError("oauth_token_error", "Token response did not contain an access token")
    if not refresh_token and record and record.get("refreshToken"):
        refresh_token = security.decrypt_secret(record.get("refreshToken"))
    expires_in = float(token_data.get("expires_in") or 3600)
    now = time.time()
    scope = str(token_data.get("scope") or (record or {}).get("scope") or "")
    saved = {
        "accountKey": account_key,
        "email": email or (record or {}).get("email") or account_key,
        "accessToken": security.encrypt_secret(access_token),
        "refreshToken": security.encrypt_secret(refresh_token) if refresh_token else "",
        "expiresAt": now + expires_in,
        "scope": scope,
        "connectedAt": float((record or {}).get("connectedAt") or now),
        "isDefault": bool((record or {}).get("isDefault")),
    }
    if gmail_store is not None:
        gmail_store.save_account(uid, saved)
    else:  # pragma: no cover - defensive
        logger.error("Gmail store unavailable; token was not persisted")
    return saved


def _ensure_access(record: Dict[str, Any], tenant: Optional[Dict[str, Any]] = None,
                   *, force_refresh: bool = False) -> Tuple[str, Dict[str, Any]]:
    access = security.decrypt_secret(record.get("accessToken") or "")
    refresh = security.decrypt_secret(record.get("refreshToken") or "")
    expires_at = float(record.get("expiresAt") or 0)
    if not force_refresh and access and expires_at and time.time() + 60 < expires_at:
        return access, record
    if not refresh:
        raise GmailError(
            "token_expired",
            "The Gmail access token has expired and no refresh token is available. Reconnect Gmail.",
        )
    try:
        token_data = refresh_tokens(refresh, tenant)
    except GmailError as exc:
        if exc.code == "oauth_token_error" and "invalid_grant" in str(exc):
            raise GmailError(
                "revoked",
                "Google revoked the Gmail connection. Reconnect the account to continue.",
                status=exc.status,
            ) from exc
        raise
    new_refresh = str(token_data.get("refresh_token") or refresh)
    saved = _save_token_record(
        str(record.get("tenantUid") or ""),
        record,
        token_data,
        str(record.get("email") or ""),
        str(record.get("accountKey") or ""),
    )
    if gmail_store is not None and saved:
        # _save_token_record persists without tenantUid; reload the full record.
        reloaded = gmail_store.get_account(str(record.get("tenantUid") or ""), str(record.get("accountKey") or ""), include_tokens=True)
        if reloaded:
            return security.decrypt_secret(reloaded.get("accessToken") or ""), reloaded
    return security.decrypt_secret(saved.get("accessToken") or ""), saved


def _select(tenant: Dict[str, Any], account: Optional[str] = None) -> Dict[str, Any]:
    uid = str(tenant.get("uid") or "")
    if not uid:
        raise GmailError("no_tenant", "No workspace is associated with this Gmail connection.")
    if gmail_store is None:
        raise GmailError("storage_unavailable", "Gmail storage is unavailable.")
    record = gmail_store.get_account(uid, account, include_tokens=True)
    if not record:
        raise GmailError(
            "no_account",
            "No Gmail account is connected. Open Console > Gmail and connect your account.",
        )
    record["tenantUid"] = uid
    return record


def _request(method: str, path: str, tenant: Dict[str, Any], account: Optional[str] = None, *,
            params: Optional[Dict[str, Any]] = None, json_body: Any = None,
            max_bytes: int = 4 * 1024 * 1024) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    record = _select(tenant, account)
    uid = str(record.get("tenantUid") or "")
    access, record = _ensure_access(record, tenant)
    url = GMAIL_API_BASE + ("" if path.startswith("/") else "/") + path
    headers = {"Authorization": f"Bearer {access}", "Accept": "application/json"}
    if json_body is not None:
        headers["Content-Type"] = "application/json"

    def send(retry: bool) -> Tuple[int, Dict[str, str], bytes]:
        try:
            return security.safe_request(
                method, url, headers=headers, params=params, json_body=json_body,
                timeout=_TOOL_TIMEOUT, max_bytes=max_bytes,
            )
        except security.UnsafeURLError as exc:
            raise GmailError("invalid_upstream", str(exc)) from exc

    status, _headers, body = send(True)
    if status == 401 and not retry:
        refresh = security.decrypt_secret(record.get("refreshToken") or "")
        if refresh:
            access, record = _ensure_access(record, tenant, force_refresh=True)
            headers["Authorization"] = f"Bearer {access}"
            status, _headers, body = send(False)
    if status >= 400:
        text = body.decode("utf-8", errors="replace") if isinstance(body, bytes) else str(body or "")
        parsed: Dict[str, Any] = {}
        try:
            parsed = json.loads(text) if text.strip() else {}
        except Exception:
            parsed = {}
        error = str(parsed.get("error") or "")
        description = ""
        if isinstance(error, dict):
            description = str(error.get("description") or error.get("message") or "")
            error = str(error.get("code") or "error")
        elif isinstance(parsed.get("error"), str):
            description = str(parsed.get("error_description") or "")
            error = str(parsed.get("error"))
        message = description or error or f"Gmail HTTP {status}"
        code = "gmail_api_error"
        if status == 401:
            code = "unauthorized"
        elif status == 403:
            code = "permission_denied"
            if "insufficientPermissions" in message or "not authorized" in message.lower():
                code = "scope_denied"
        elif status == 429:
            code = "rate_limited"
        elif status >= 500:
            code = "upstream_error"
        raise GmailError(code, message, status=status, retryable=status in (429, 500, 502, 503, 504))
    try:
        parsed = json.loads(body) if body and str(body).strip() else {}
    except Exception as exc:
        raise GmailError("invalid_response", "Gmail returned a non-JSON response") from exc
    if not isinstance(parsed, dict):
        parsed = {"value": parsed}
    return parsed, record


def _require_scope(record: Dict[str, Any], *needed: str) -> None:
    scope = str(record.get("scope") or "")
    granted = {item.strip() for item in scope.split() if item.strip()}
    for item in needed:
        if not item:
            continue
        if item in granted or item.split("/auth/")[-1] in {g.split("/auth/")[-1] for g in granted}:
            continue
        raise GmailError(
            "scope_denied",
            f"The connected Google account is missing the required scope: {item}. Reconnect Gmail.",
        )


# ---------------------------------------------------------------------------
# Message parsing helpers
# ---------------------------------------------------------------------------

def _headers(payload: Dict[str, Any]) -> List[Dict[str, str]]:
    raw = payload.get("headers") or []
    return [h for h in raw if isinstance(h, dict) and h.get("name")]


def _header(payload: Dict[str, Any], name: str) -> str:
    wanted = name.lower()
    for item in _headers(payload):
        if str(item.get("name", "")).lower() == wanted:
            return str(item.get("value") or "")
    return ""


def _decode_body_data(data: str) -> str:
    try:
        return _b64url_decode(data).decode("utf-8", errors="replace")
    except Exception:
        return ""


def _walk_payload(payload: Dict[str, Any], text_parts: List[str], html_parts: List[str],
                  attachments: List[Dict[str, Any]]) -> None:
    if not isinstance(payload, dict):
        return
    mime = str(payload.get("mimeType") or "")
    body = payload.get("body") or {}
    data = body.get("data") if isinstance(body, dict) else None
    if mime == "text/plain" and data:
        text_parts.append(_decode_body_data(str(data)))
    elif mime == "text/html" and data:
        html_parts.append(_decode_body_data(str(data)))
    if mime.startswith("multipart/"):
        for part in payload.get("parts") or []:
            if isinstance(part, dict):
                _walk_payload(part, text_parts, html_parts, attachments)
        return
    if mime and not mime.startswith("text/") and data is None and payload.get("filename"):
        attachments.append({
            "filename": str(payload.get("filename") or "")[:255],
            "mimeType": mime,
            "size": int(body.get("size") or 0) if isinstance(body, dict) else 0,
            "attachmentId": str(body.get("attachmentId") or "")[:200] if isinstance(body, dict) else "",
        })


def revoke_refresh_token(refresh_token: str,
                         tenant: Optional[Dict[str, Any]] = None) -> bool:
    """Revoke a refresh token with Google (best effort)."""
    client_id, client_secret = _credentials(tenant)
    if not client_id or not refresh_token:
        return False
    data = {"token": refresh_token}
    if client_id:
        data["client_id"] = client_id
    if client_secret:
        data["client_secret"] = client_secret
    try:
        status, _headers, _body = security.safe_request(
            "POST", GOOGLE_REVOKE_URL, data=data, timeout=10.0, max_bytes=64 * 1024,
        )
        return status in (200, 201)
    except Exception:
        return False


def store_tokens(uid: str, token_data: Dict[str, Any], email: str,
                 account_key: str, existing: Optional[Dict[str, Any]] = None) -> bool:
    """Persist a new token set (encrypted) for an account."""
    if gmail_store is None:
        return False
    record = _save_token_record(uid, existing, token_data, email, account_key)
    return bool(record)


def new_authorize_request() -> Tuple[str, str, str]:
    """Return (state, code_verifier, code_challenge) for a Google authorization."""
    state = secrets.token_urlsafe(32)
    verifier, challenge = _pkce_pair()
    return state, verifier, challenge


def get_user_info(access_token: str) -> Dict[str, Any]:
    return _userinfo(access_token)


def _message_detail(message: Dict[str, Any]) -> Dict[str, Any]:
    payload = message.get("payload") or {}
    text_parts: List[str] = []
    html_parts: List[str] = []
    attachments: List[Dict[str, Any]] = []
    _walk_payload(payload, text_parts, html_parts, attachments)
    text = "\n".join(p for p in text_parts if p).strip()
    html = "\n".join(p for p in html_parts if p).strip()
    if len(text) > MAX_MESSAGE_CHARS:
        text = text[:MAX_MESSAGE_CHARS] + "\n\n[truncated]"
    if len(html) > MAX_MESSAGE_CHARS:
        html = html[:MAX_MESSAGE_CHARS] + "\n\n[truncated]"
    internal = int(message.get("internalDate") or 0)
    date_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(internal / 1000)) if internal else ""
    headers = {}
    for item in _headers(payload):
        key = str(item.get("name") or "").lower()
        if key and key not in headers:
            headers[key] = str(item.get("value") or "")
    return {
        "id": str(message.get("id") or ""),
        "threadId": str(message.get("threadId") or ""),
        "labelIds": [str(x) for x in (message.get("labelIds") or [])],
        "snippet": str(message.get("snippet") or "")[:500],
        "internalDate": internal,
        "date": date_iso,
        "headers": headers,
        "from": headers.get("from", ""),
        "to": headers.get("to", ""),
        "cc": headers.get("cc", ""),
        "bcc": headers.get("bcc", ""),
        "subject": headers.get("subject", ""),
        "messageId": headers.get("message-id", ""),
        "body": {"text": text, "html": html},
        "attachments": attachments,
    }


def _message_summary(message: Dict[str, Any]) -> Dict[str, Any]:
    payload = message.get("payload") or {}
    internal = int(message.get("internalDate") or 0)
    date_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(internal / 1000)) if internal else ""
    return {
        "id": str(message.get("id") or ""),
        "threadId": str(message.get("threadId") or ""),
        "labelIds": [str(x) for x in (message.get("labelIds") or [])],
        "snippet": str(message.get("snippet") or "")[:500],
        "internalDate": internal,
        "date": date_iso,
        "from": _header(payload, "From"),
        "to": _header(payload, "To"),
        "cc": _header(payload, "Cc"),
        "subject": _header(payload, "Subject"),
    }


def _recipients(value: Any) -> str:
    if isinstance(value, list):
        return ", ".join(str(v) for v in value if str(v).strip())
    return str(value or "")


def _build_mime(*, to: str, subject: str, body: str, html: str = "",
                cc: str = "", bcc: str = "", sender: str = "",
                in_reply_to: str = "", references: str = "") -> str:
    message = EmailMessage()
    message["To"] = _recipients(to)
    if cc:
        message["Cc"] = _recipients(cc)
    if bcc:
        message["Bcc"] = _recipients(bcc)
    if sender:
        message["From"] = sender
    message["Subject"] = str(subject or "")
    message["Date"] = formatdate(localtime=False)
    message["Message-ID"] = make_msgid(domain=None)
    if in_reply_to:
        message["In-Reply-To"] = in_reply_to
    if references:
        message["References"] = references
    if html and body:
        message.set_content(body)
        message.add_alternative(html, subtype="html")
    else:
        message.set_content(body or "")
    return _b64url(message.as_bytes())


def _send(tenant: Dict[str, Any], args: Dict[str, Any], *, reply: bool) -> Dict[str, Any]:
    args = args if isinstance(args, dict) else {}
    account = args.get("account") or args.get("account_id") or args.get("email")
    reply_to_message: Optional[Dict[str, Any]] = None
    if reply:
        message_id = str(args.get("message_id") or args.get("id") or "").strip()
        if not message_id:
            raise GmailError("invalid_request", "message_id is required to reply")
        reply_to_message, _record = _request(
            "GET", f"/users/me/messages/{message_id}", tenant, account,
            params={"format": "full", "metadataHeaders": "Message-ID,References"},
        )
    record = _select(tenant, account)
    _require_scope(record, "https://www.googleapis.com/auth/gmail.send")

    if reply_to_message is not None:
        headers = reply_to_message.get("payload") or {}
        original_subject = _header(headers, "Subject") or "Re:"
        subject = str(args.get("subject") or "").strip()
        if not subject:
            if original_subject.lower().startswith(("re:", "aw:", "sv:")):
                subject = original_subject
            else:
                subject = f"Re: {original_subject}"
        in_reply_to = _header(headers, "Message-ID") or _header(headers, "In-Reply-To")
        references = _header(headers, "References")
        if _header(headers, "Message-ID"):
            references = f"{references} {_header(headers, 'Message-ID')}".strip()
        to = str(args.get("to") or args.get("reply_to") or _header(headers, "From") or "").strip()
        cc = str(args.get("cc") or "")
        bcc = str(args.get("bcc") or "")
        thread_id = str(reply_to_message.get("threadId") or "")
    else:
        subject = str(args.get("subject") or "").strip()
        if not subject:
            raise GmailError("invalid_request", "subject is required")
        to = _recipients(args.get("to") or args.get("to_email") or args.get("recipient") or "")
        cc = str(args.get("cc") or "")
        bcc = str(args.get("bcc") or "")
        thread_id = str(args.get("thread_id") or "")
        in_reply_to = ""
        references = ""
    body = str(args.get("body") or args.get("text") or "")
    html = str(args.get("html") or "")
    if not body.strip() and not html.strip():
        raise GmailError("invalid_request", "body or html is required")
    sender = str(record.get("email") or "")
    raw = _build_mime(
        to=to, subject=subject, body=body, html=html, cc=cc, bcc=bcc, sender=sender,
        in_reply_to=in_reply_to, references=references,
    )
    payload: Dict[str, Any] = {"raw": raw}
    if thread_id:
        payload["threadId"] = thread_id
    data, _record = _request("POST", "/users/me/messages/send", tenant, account, json_body=payload)
    return {
        "account": record.get("email") or "",
        "id": str(data.get("id") or ""),
        "threadId": str(data.get("threadId") or thread_id or ""),
        "labelIds": [str(x) for x in (data.get("labelIds") or [])],
        "subject": subject,
        "to": to,
    }


# ---------------------------------------------------------------------------
# Public tool implementations (return data; execute_* wraps them for MCP/WhatsApp)
# ---------------------------------------------------------------------------

def search_emails(tenant: Dict[str, Any], query: str = "", max_results: int = 25,
                 include_spam_trash: bool = False, account: Optional[str] = None) -> Dict[str, Any]:
    record = _select(tenant, account)
    uid = str(record.get("tenantUid") or "")
    _require_scope(record, "https://www.googleapis.com/auth/gmail.messages.readonly")
    try:
        max_results = max(1, min(MAX_RESULTS, int(max_results)))
    except (TypeError, ValueError):
        max_results = 25
    params: Dict[str, Any] = {"maxResults": max_results}
    if str(query or "").strip():
        params["q"] = str(query).strip()[:2000]
    if include_spam_trash:
        params["includeSpamTrash"] = "true"
    data, _record = _request("GET", "/users/me/messages", tenant, account, params=params)
    items = data.get("messages") or []
    messages: List[Dict[str, Any]] = []
    for item in items[:max_results]:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        msg, _r = _request(
            "GET", f"/users/me/messages/{item['id']}", tenant, account,
            params={"format": "metadata", "metadataHeaders": "From,To,Cc,Bcc,Subject,Date"},
        )
        messages.append(_message_summary(msg))
    return {
        "account": record.get("email") or "",
        "query": str(query or ""),
        "count": len(messages),
        "messages": messages,
    }


def get_email(tenant: Dict[str, Any], message_id: str, fmt: str = "full",
              account: Optional[str] = None) -> Dict[str, Any]:
    record = _select(tenant, account)
    _require_scope(record, "https://www.googleapis.com/auth/gmail.messages.readonly")
    fmt = str(fmt or "full").lower()
    if fmt not in ("full", "metadata", "minimal", "raw"):
        fmt = "full"
    params: Dict[str, Any] = {"format": fmt}
    if fmt in ("metadata", "full"):
        params["metadataHeaders"] = "From,To,Cc,Bcc,Subject,Date,Message-ID,References"
    data, _record = _request("GET", f"/users/me/messages/{message_id}", tenant, account, params=params)
    if fmt == "raw":
        return {"account": record.get("email") or "", "id": str(message_id), "raw": str(data.get("raw") or "")}
    return {"account": record.get("email") or "", "message": _message_detail(data)}


def send_email(tenant: Dict[str, Any], args: Dict[str, Any]) -> Dict[str, Any]:
    return _send(tenant, args, reply=False)


def reply_email(tenant: Dict[str, Any], args: Dict[str, Any]) -> Dict[str, Any]:
    return _send(tenant, args, reply=True)


def list_labels(tenant: Dict[str, Any], account: Optional[str] = None) -> Dict[str, Any]:
    record = _select(tenant, account)
    _require_scope(record, "https://www.googleapis.com/auth/gmail.messages.readonly")
    data, _record = _request("GET", "/users/me/labels", tenant, account)
    labels = [
        {"id": str(x.get("id") or ""), "name": str(x.get("name") or ""), "type": str(x.get("type") or "")}
        for x in (data.get("labels") or []) if isinstance(x, dict)
    ]
    return {"account": record.get("email") or "", "count": len(labels), "labels": labels}


def get_email_thread(tenant: Dict[str, Any], thread_id: str, max_messages: int = 25,
                    account: Optional[str] = None) -> Dict[str, Any]:
    record = _select(tenant, account)
    _require_scope(record, "https://www.googleapis.com/auth/gmail.messages.readonly")
    try:
        max_messages = max(1, min(MAX_THREAD_MESSAGES, int(max_messages)))
    except (TypeError, ValueError):
        max_messages = 25
    data, _record = _request("GET", f"/users/me/threads/{thread_id}", tenant, account, params={"format": "full"})
    messages = [_message_detail(m) for m in (data.get("messages") or []) if isinstance(m, dict)]
    messages = messages[-max_messages:]
    return {
        "account": record.get("email") or "",
        "id": str(data.get("id") or thread_id),
        "messageCount": int(data.get("messageCount") or len(messages)),
        "snippet": str(data.get("snippet") or "")[:500],
        "messages": messages,
    }


_TOOLS: Tuple[str, ...] = (
    "search_emails", "get_email", "send_email", "reply_email", "list_labels", "get_email_thread",
)


def execute_gmail_tool(tenant: Dict[str, Any], name: str, args: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Execute one Gmail tool and return ``{"ok": bool, "text": str}``."""
    args = args if isinstance(args, dict) else {}
    started = time.time()
    account = str(args.get("account") or args.get("account_id") or args.get("email") or "")
    try:
        if name == "search_emails":
            data = search_emails(
                tenant,
                query=str(args.get("query") or args.get("q") or ""),
                max_results=int(args.get("max_results") or args.get("maxResults") or 25),
                include_spam_trash=bool(args.get("include_spam_trash") or args.get("includeSpamTrash")),
                account=account or None,
            )
        elif name == "get_email":
            data = get_email(
                tenant,
                message_id=str(args.get("message_id") or args.get("id") or ""),
                fmt=str(args.get("format") or "full"),
                account=account or None,
            )
        elif name == "send_email":
            data = send_email(tenant, args)
        elif name == "reply_email":
            data = reply_email(tenant, args)
        elif name == "list_labels":
            data = list_labels(tenant, account or None)
        elif name == "get_email_thread":
            data = get_email_thread(
                tenant,
                thread_id=str(args.get("thread_id") or args.get("threadId") or ""),
                max_messages=int(args.get("max_messages") or args.get("maxMessages") or 25),
                account=account or None,
            )
        else:
            return {"ok": False, "text": f"Unknown Gmail tool: {name}"}
        text = json.dumps(data, ensure_ascii=False, default=str)
        if len(text) > 8192:
            text = text[:8170] + "\n\n...[truncated]"
        logger.info("gmail tool=%s account=%s ok=true ms=%d", name, _mask_email(data.get("account")), int((time.time() - started) * 1000))
        return {"ok": True, "text": text}
    except GmailError as exc:
        logger.warning("gmail tool=%s account=%s ok=false code=%s status=%s", name, _mask_email(account), exc.code, exc.status)
        return {"ok": False, "text": f"Gmail error ({exc.code}): {exc.message}"}
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("gmail tool=%s failed: %s", name, str(exc)[:200])
        return {"ok": False, "text": f"Gmail tool failed: {str(exc)[:300]}"}


def _mask_email(value: Any) -> str:
    email = str(value or "")
    if "@" not in email:
        return email[:4] + "…" if email else ""
    local, domain = email.split("@", 1)
    return f"{local[:1]}***@{domain}"


def gmail_tool_definitions() -> List[Dict[str, Any]]:
    """Return the six Gmail tool schemas (without tenant-specific availability)."""
    return [
        {
            "name": "search_emails",
            "description": "Search the connected Gmail account with Gmail query syntax (from:, to:, subject:, is:unread, newer_than:7d, etc.). Returns matching message summaries.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Gmail search query. Empty string returns recent messages."},
                    "max_results": {"type": "integer", "description": "Maximum results, 1-50 (default 25)."},
                    "include_spam_trash": {"type": "boolean", "description": "Include spam and trash (default false)."},
                    "account": {"type": "string", "description": "Optional Gmail account email or account id. Omit for the default account."},
                },
                "required": [],
            },
            "readOnly": True,
            "sourceId": "__gmail__",
            "sourceName": "Gmail",
            "rawName": "search_emails",
            "kind": "gmail",
            "builtin": "search_emails",
        },
        {
            "name": "get_email",
            "description": "Get one message by id with headers, body text/HTML and attachment metadata.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "message_id": {"type": "string", "description": "Gmail message id from search_emails."},
                    "format": {"type": "string", "enum": ["full", "metadata", "minimal"], "description": "Message format (default full)."},
                    "account": {"type": "string", "description": "Optional Gmail account email or account id. Omit for the default account."},
                },
                "required": ["message_id"],
            },
            "readOnly": True,
            "sourceId": "__gmail__",
            "sourceName": "Gmail",
            "rawName": "get_email",
            "kind": "gmail",
            "builtin": "get_email",
        },
        {
            "name": "send_email",
            "description": "Send an email from the connected Gmail account. Requires the gmail.send scope and MCP link write access (or explicit user confirmation in WhatsApp).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "to": {"type": "string", "description": "Recipient email address(es), comma-separated."},
                    "cc": {"type": "string", "description": "Optional CC recipients."},
                    "bcc": {"type": "string", "description": "Optional BCC recipients."},
                    "subject": {"type": "string", "description": "Email subject."},
                    "body": {"type": "string", "description": "Plain-text body."},
                    "html": {"type": "string", "description": "Optional HTML body. When both body and html are provided, multipart/alternative is used."},
                    "thread_id": {"type": "string", "description": "Optional Gmail thread id to append to."},
                    "account": {"type": "string", "description": "Optional Gmail account email or account id. Omit for the default account."},
                },
                "required": ["to", "subject", "body"],
            },
            "readOnly": False,
            "sourceId": "__gmail__",
            "sourceName": "Gmail",
            "rawName": "send_email",
            "kind": "gmail",
            "builtin": "send_email",
        },
        {
            "name": "reply_email",
            "description": "Reply to a message, preserving thread and In-Reply-To/References headers. Requires the gmail.send scope and MCP link write access.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "message_id": {"type": "string", "description": "Gmail message id being replied to."},
                    "body": {"type": "string", "description": "Plain-text reply body."},
                    "html": {"type": "string", "description": "Optional HTML body."},
                    "to": {"type": "string", "description": "Optional recipient override; defaults to the original sender."},
                    "cc": {"type": "string", "description": "Optional CC recipients."},
                    "bcc": {"type": "string", "description": "Optional BCC recipients."},
                    "account": {"type": "string", "description": "Optional Gmail account email or account id. Omit for the default account."},
                },
                "required": ["message_id", "body"],
            },
            "readOnly": False,
            "sourceId": "__gmail__",
            "sourceName": "Gmail",
            "rawName": "reply_email",
            "kind": "gmail",
            "builtin": "reply_email",
        },
        {
            "name": "list_labels",
            "description": "List Gmail labels (system and custom) for the connected account.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "account": {"type": "string", "description": "Optional Gmail account email or account id. Omit for the default account."},
                },
                "required": [],
            },
            "readOnly": True,
            "sourceId": "__gmail__",
            "sourceName": "Gmail",
            "rawName": "list_labels",
            "kind": "gmail",
            "builtin": "list_labels",
        },
        {
            "name": "get_email_thread",
            "description": "Get a full email thread by thread id, most recent messages last.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "thread_id": {"type": "string", "description": "Gmail thread id."},
                    "max_messages": {"type": "integer", "description": "Maximum messages to return, 1-100 (default 25)."},
                    "account": {"type": "string", "description": "Optional Gmail account email or account id. Omit for the default account."},
                },
                "required": ["thread_id"],
            },
            "readOnly": True,
            "sourceId": "__gmail__",
            "sourceName": "Gmail",
            "rawName": "get_email_thread",
            "kind": "gmail",
            "builtin": "get_email_thread",
        },
    ]


def gmail_definitions_for_tenant(tenant: Dict[str, Any], *, allow_writes: bool) -> List[Dict[str, Any]]:
    if not _is_configured(tenant):
        return []
    if gmail_store is None:
        return []
    uid = str(tenant.get("uid") or "")
    if not uid or not gmail_store.list_accounts(uid):
        return []
    out: List[Dict[str, Any]] = []
    for definition in gmail_tool_definitions():
        if not definition["readOnly"] and not allow_writes:
            continue
        item = dict(definition)
        out.append(item)
    return out