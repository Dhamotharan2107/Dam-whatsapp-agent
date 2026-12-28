"""Multi-tenant WhatsApp group assistant + per-user MCP gateway.

One workspace per account: tenant-scoped WaGate / NVIDIA / tools / settings,
7-day group context, confirmation-gated write tools, per-person and per-group
rate limits, and one Streamable HTTP MCP link per user protected by OAuth 2.1
(PKCE S256 only).
"""

from __future__ import annotations

import base64
import hashlib
import html
import json
import os
import re
import secrets
import time
import ast
import operator
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, quote, unquote, urlencode, urljoin, urlparse
import datetime as _dt
import logging

import core
import gmail
import gmail_store
import security
import tool_layer
import prompt_layers
import rag_store

DEFAULT_WAGATE_URL = "https://wagate.opendrap.website/v1"
DEFAULT_MODEL = "nvidia/nemotron-3.5-lightning-30b-a3b"
MAX_GROUP_CONTEXT_DAYS = 7
GROUP_CONTEXT_LIMIT = 15
MAX_AGENT_ROUNDS = 6
AGENT_TIME_BUDGET = 45.0
REPLY_CHUNK = 3500
MCP_CACHE_SECONDS = 300
MCP_SEND_TEXT_LIMIT = 1000
DEFAULT_MCP_SEND_PER_HOUR = 30

# Retrieval / agent tuning.
TOOL_RETRIEVAL_TOP = 12
KNOWLEDGE_TOP = 6
KNOWLEDGE_THRESHOLD = 0.25
TOOL_CALL_TIMEOUT = 20.0
TOOL_MEMORY_TTL = 1800.0  # 30 minutes
LATE_NOTICE_THRESHOLD = 8.0  # seconds before sending "Checking this for you..."

_GENERIC_ASSISTANT_RE = re.compile(
    r"your\s+whatsapp\s+assistant|ready\s+to\s+help\s+with\s+whatever\s+you\s+need|"
    r"I(?:'m|\s+am)\s+your\s+(?:ai\s+|whatsapp\s+)?assistant\s+here",
    re.IGNORECASE,
)


def _is_generic_assistant_line(text: str) -> bool:
    return bool(_GENERIC_ASSISTANT_RE.search(str(text or "")))


def _strip_generic_persona_boilerplate(tenant: Dict[str, Any], text: str) -> str:
    """Remove generic assistant intros when a saved Agent persona is active."""
    persona = str(((tenant or {}).get("model") or {}).get("prompt") or "").strip()
    answer = str(text or "").strip()
    if not persona or not answer or not _is_generic_assistant_line(answer):
        return answer
    parts = re.split(r"(?<=[.!?])\s+|\n+", answer)
    kept = [part.strip() for part in parts if part.strip() and not _is_generic_assistant_line(part)]
    return " ".join(kept).strip()


def _clean_poisoned_chat_history(tenant: Dict[str, Any]) -> bool:
    """Drop old assistant messages that only repeat generic assistant boilerplate."""
    persona = str(((tenant or {}).get("model") or {}).get("prompt") or "").strip()
    history = tenant.get("chatHistory")
    if not persona or not isinstance(history, list):
        return False
    cleaned = [
        item for item in history
        if not (isinstance(item, dict) and item.get("role") == "assistant"
                and _is_generic_assistant_line(item.get("text") or ""))
    ]
    if len(cleaned) == len(history):
        return False
    tenant["chatHistory"] = cleaned
    return True


_CALCULATE_TOOL = {
    "name": "calculate",
    "description": "Safe arithmetic: numbers, + - * / %, parentheses, round, min, max, sum.",
    "inputSchema": {
        "type": "object",
        "properties": {
            "expression": {"type": "string", "description": "A single arithmetic expression."}
        },
        "required": ["expression"],
    },
    "readOnly": True,
    "sourceId": "__builtin__",
    "sourceName": "built-in",
    "kind": "builtin",
    "raw": {},
}

_TENANT_MEMORY: Dict[str, Dict[str, Any]] = {}
_OAUTH_GLOBAL_MEMORY: Dict[str, Any] = {}
_OAUTH_PENDING: Dict[str, Dict[str, Any]] = {}
_UPSTREAM_OAUTH_PENDING: Dict[str, Dict[str, Any]] = {}
_TOOL_INDEX_MEMORY: Dict[str, Dict[str, Any]] = {}


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _json_response(status: int, payload: Any, headers: Optional[Dict[str, str]] = None) -> Tuple[int, Dict[str, str], bytes]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    out = {**core.CORS_HEADERS, "Content-Type": "application/json; charset=utf-8"}
    if headers:
        out.update(headers)
    return status, out, data


def _html_response(status: int, markup: str, headers: Optional[Dict[str, str]] = None) -> Tuple[int, Dict[str, str], bytes]:
    out = {"Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store"}
    if headers:
        out.update(headers)
    return status, out, markup.encode("utf-8")


def _parse_body(body: bytes) -> Optional[Dict[str, Any]]:
    try:
        data = json.loads(body.decode("utf-8") or "{}")
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _parse_multipart_file(body: bytes, headers: Optional[Dict[str, str]]) -> Optional[Tuple[str, str, bytes]]:
    """Return (filename, mime, bytes) for the first file part in a multipart body."""
    ctype = core._header(headers, "content-type") or ""
    if "multipart/form-data" not in ctype.lower():
        return None
    match = re.search(r'boundary="?([^";]+)"?', ctype, re.IGNORECASE)
    if not match:
        return None
    try:
        from email.parser import BytesParser
        from email.policy import default as _email_policy

        header_block = ("Content-Type: " + ctype + "\r\nMIME-Version: 1.0\r\n\r\n").encode("utf-8")
        message = BytesParser(policy=_email_policy).parsebytes(header_block + (body or b""))
        if not message.is_multipart():
            return None
        for part in message.iter_parts():
            filename = part.get_filename()
            if not filename:
                continue
            payload = part.get_payload(decode=True) or b""
            return os.path.basename(filename), part.get_content_type() or "", payload
    except Exception:
        return None
    return None


def _slug(value: str, fallback: str = "source") -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", str(value or "").strip().lower()).strip("_")
    return slug[:32] or fallback


def _allow_stdio() -> bool:
    return os.environ.get("ALLOW_STDIO", "").strip().lower() in ("1", "true", "yes", "on")


def _base_url(headers: Optional[Dict[str, str]]) -> str:
    configured = os.environ.get("PUBLIC_BASE_URL", "").strip().rstrip("/")
    if configured:
        return configured
    host = core._header(headers, "x-forwarded-host") or core._header(headers, "host")
    if host:
        proto = core._header(headers, "x-forwarded-proto")
        if not proto:
            proto = "http" if host.startswith(("localhost", "127.0.0.1")) else "https"
        return f"{proto}://{host}".rstrip("/")
    return "https://dam-whatsapp-agent.vercel.app"


def _preview(value: Any, limit: int = 600) -> str:
    return core._payload_preview(value, limit)


# ---------------------------------------------------------------------------
# Tenant state (Postgres JSONB state when DATABASE_URL is configured)
# ---------------------------------------------------------------------------

def default_tenant(uid: str) -> Dict[str, Any]:
    return {
        "uid": uid,
        "whatsapp": {
            "wagateUrl": DEFAULT_WAGATE_URL,
            "deviceId": "",
            "wagateToken": "",
            "webhookSecret": "",
            "botNumber": "",
            "googleClientId": "",
            "googleClientSecret": "",
            "connected": False,
        },
        "groups": [],
        "privateChat": {"enabled": True, "limitGroups": False, "numbers": []},
        "tools": [],
        "model": {
            "apiKey": "",
            "model": DEFAULT_MODEL,
            "prompt": "",
            "confirm": "ask",
            "perPerson": 20,
            "perGroup": 60,
        },
        "activity": [],
        "chatHistory": [],
        "stats": {"questions": 0, "toolCalls": 0},
        "groupMessages": [],
        "sentIds": [],
        "confirmations": {},
        "rate": {},
        "rateNotices": {},
        "mcpLink": {
            "url": "",
            "wa": {"enabled": False, "direct": False, "groups": [], "perHour": DEFAULT_MCP_SEND_PER_HOUR},
            "allowWrites": False,
        },
        "oauth": {"tokens": [], "clients": []},
        "gmail": {"enabled": False, "agents": ["recruiter", "freelance"]},
        "audit": [],
        "payloadPreviews": [],
    }


def _tenant_key(uid: str) -> str:
    return f"tenant:{uid}"


def get_tenant(uid: str) -> Dict[str, Any]:
    uid = str(uid)
    # Always prefer the shared database when available so a settings save on
    # one serverless instance is visible to /ask on another warm instance.
    loaded = core._db_load_state(_tenant_key(uid))
    state = loaded if isinstance(loaded, dict) else _TENANT_MEMORY.get(uid)
    if not isinstance(state, dict):
        state = default_tenant(uid)
    # Fill in keys added in newer versions without dropping stored data.
    base = default_tenant(uid)
    for key, value in base.items():
        if key not in state:
            state[key] = value
        elif isinstance(value, dict) and isinstance(state.get(key), dict):
            for sub, subval in value.items():
                state[key].setdefault(sub, subval)
    _TENANT_MEMORY[uid] = state
    return state


def save_tenant(uid: str, state: Dict[str, Any]) -> None:
    uid = str(uid)
    _TENANT_MEMORY[uid] = state
    core._db_save_state(_tenant_key(uid), state)


def reset_tenant_memory() -> None:
    _TENANT_MEMORY.clear()
    _OAUTH_PENDING.clear()
    _OAUTH_GLOBAL_MEMORY.clear()
    _UPSTREAM_OAUTH_PENDING.clear()


def _users() -> Dict[str, Any]:
    return core._load_users()


def _find_user_any(users: Dict[str, Any], ident: str) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    ident = str(ident or "").strip()
    if not ident:
        return None, None
    key, user = core._find_user(users, uid=ident)
    if user:
        return key, user
    key, user = core._find_user(users, username=ident)
    if user:
        return key, user
    for uid, rec in users.items():
        if isinstance(rec, dict) and str(rec.get("mcpSlug") or "").lower() == ident.lower():
            return uid, rec
    return None, None


def _owner_username(uid: str, user: Dict[str, Any]) -> str:
    return str(user.get("username") or uid).strip().lower() or uid


def _whatsapp_token(tenant: Dict[str, Any]) -> str:
    return security.decrypt_secret((tenant.get("whatsapp") or {}).get("wagateToken"))


def _model_api_key(tenant: Dict[str, Any]) -> str:
    stored = security.decrypt_secret((tenant.get("model") or {}).get("apiKey"))
    return stored or os.environ.get("NVIDIA_API_KEY", "").strip()


def _tool_auth_value(tool: Dict[str, Any]) -> str:
    return security.decrypt_secret(tool.get("authValue"))


def _tool_spec(tool: Dict[str, Any], tenant: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    if tenant is not None:
        _refresh_tool_oauth(tenant, tool)
    return {
        "transport": tool.get("transport") or "http",
        "url": tool.get("url") or "",
        "command": tool.get("command") or "",
        "auth": tool.get("auth") or "none",
        "authValue": _tool_auth_value(tool),
    }


def _tool_headers(tool: Dict[str, Any]) -> Dict[str, str]:
    auth = str(tool.get("auth") or "none").lower()
    value = _tool_auth_value(tool)
    if not value:
        return {}
    if auth in ("bearer", "oauth"):
        return {"Authorization": f"Bearer {value}"}
    if auth == "header" and ":" in value:
        name, val = value.split(":", 1)
        return {name.strip(): val.strip()}
    return {}


# ---------------------------------------------------------------------------
# Upstream MCP OAuth 2.1 client (discovery, DCR, PKCE, refresh)
# ---------------------------------------------------------------------------

def _oauth_json_request(method: str, url: str, *, headers: Optional[Dict[str, str]] = None,
                        params: Optional[Dict[str, Any]] = None,
                        json_body: Any = None, data: Any = None, timeout: float = 12.0):
    status, resp_headers, body = security.safe_request(
        method, url, headers=headers, params=params,
        json_body=json_body, data=data, timeout=timeout,
    )
    text = body.decode("utf-8", errors="replace") if isinstance(body, bytes) else str(body or "")
    parsed: Any = None
    if text.strip():
        try:
            parsed = json.loads(text)
        except Exception:
            parsed = None
    return status, resp_headers or {}, parsed, text


def _discover_auth_server_metadata(issuer: str) -> Dict[str, Any]:
    parsed = urlparse(issuer)
    if parsed.scheme != "https" or not parsed.netloc:
        raise RuntimeError("OAuth authorization server must be a public HTTPS URL")
    origin = f"{parsed.scheme}://{parsed.netloc}"
    path = parsed.path.rstrip("/")
    candidates: List[str] = []
    if path:
        candidates.append(f"{origin}/.well-known/oauth-authorization-server{path}")
        candidates.append(f"{origin}/.well-known/openid-configuration{path}")
    candidates.append(f"{origin}/.well-known/oauth-authorization-server")
    candidates.append(f"{origin}/.well-known/openid-configuration")
    if not path:
        candidates.append(f"{issuer.rstrip('/')}/.well-known/openid-configuration")
    seen = set()
    for url in candidates:
        if url in seen:
            continue
        seen.add(url)
        try:
            status, _, data, _ = _oauth_json_request("GET", url, headers={"Accept": "application/json"})
        except Exception:
            continue
        if status == 200 and isinstance(data, dict) and data.get("authorization_endpoint") and data.get("token_endpoint"):
            return data
    raise RuntimeError("Could not discover the OAuth authorization server metadata")


def _discover_oauth_metadata(mcp_url: str) -> Dict[str, Any]:
    security.validate_url(mcp_url)
    parsed = urlparse(mcp_url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    path = parsed.path.rstrip("/")
    metadata_urls: List[str] = []
    if path:
        metadata_urls.append(f"{origin}/.well-known/oauth-protected-resource{path}")
    metadata_urls.append(f"{origin}/.well-known/oauth-protected-resource")

    # Some MCP servers advertise their resource-metadata URL in a 401 challenge.
    try:
        status, resp_headers, _ = security.safe_request(
            "POST", mcp_url,
            headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream"},
            json_body={
                "jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26", "capabilities": {},
                    "clientInfo": {"name": "dam-whatsapp-agent", "version": "1.0"},
                },
            },
            timeout=8.0,
        )
        if status == 401:
            www = {str(k).lower(): str(v) for k, v in (resp_headers or {}).items()}.get("www-authenticate", "")
            match = re.search(r'resource_metadata="?([^",\s]+)', www)
            if match:
                metadata_urls.insert(0, urljoin(mcp_url, match.group(1).strip('"')))
    except Exception:
        pass

    resource_meta: Dict[str, Any] = {}
    for meta_url in metadata_urls:
        try:
            status, _, data, _ = _oauth_json_request("GET", meta_url, headers={"Accept": "application/json"})
        except Exception:
            continue
        if status == 200 and isinstance(data, dict):
            resource_meta = data
            resource_meta["_metadataUrl"] = meta_url
            break

    if resource_meta.get("authorization_endpoint") and resource_meta.get("token_endpoint"):
        resource_meta.setdefault("resource", mcp_url)
        return resource_meta

    resource = str(resource_meta.get("resource") or mcp_url)
    auth_servers = resource_meta.get("authorization_servers") or []
    if isinstance(auth_servers, str):
        auth_servers = [auth_servers]
    issuer = str(auth_servers[0]) if auth_servers else origin
    as_meta = _discover_auth_server_metadata(issuer)
    merged = dict(as_meta)
    if resource_meta.get("scopes_supported"):
        merged["scopes_supported"] = resource_meta.get("scopes_supported")
    merged["resource"] = resource
    merged["issuer"] = str(as_meta.get("issuer") or issuer)
    return merged


def _register_upstream_client(metadata: Dict[str, Any], redirect_uri: str) -> Dict[str, str]:
    endpoint = str(metadata.get("registration_endpoint") or "").strip()
    if not endpoint:
        raise RuntimeError("The MCP OAuth server does not support dynamic client registration")
    supported = metadata.get("token_endpoint_auth_methods_supported") or []
    method = "none"
    if isinstance(supported, list) and supported and "none" not in supported:
        if "client_secret_post" in supported:
            method = "client_secret_post"
        elif "client_secret_basic" in supported:
            method = "client_secret_basic"
    body = {
        "client_name": "DAM WhatsApp Agent",
        "redirect_uris": [redirect_uri],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": method,
    }
    status, _, data, text = _oauth_json_request(
        "POST", endpoint,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        json_body=body, timeout=15.0,
    )
    if status not in (200, 201) or not isinstance(data, dict) or not data.get("client_id"):
        raise RuntimeError(f"OAuth client registration failed ({status}): {text[:180]}")
    return {
        "clientId": str(data.get("client_id")),
        "clientSecret": str(data.get("client_secret") or ""),
        "authMethod": str(data.get("token_endpoint_auth_method") or method),
    }


def _oauth_token_request(token_endpoint: str, form: Dict[str, Any], client_id: str,
                         client_secret: str = "", auth_method: str = "none") -> Dict[str, Any]:
    headers = {"Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded"}
    data = {str(k): str(v) for k, v in form.items() if v is not None and str(v) != ""}
    if client_id:
        data.setdefault("client_id", client_id)
    if client_secret:
        if auth_method == "client_secret_basic":
            raw = base64.b64encode(f"{client_id}:{client_secret}".encode("utf-8")).decode("ascii")
            headers["Authorization"] = f"Basic {raw}"
        else:
            data["client_secret"] = client_secret
    status, _, parsed, text = _oauth_json_request(
        "POST", token_endpoint, headers=headers, data=data, timeout=15.0,
    )
    if status not in (200, 201) or not isinstance(parsed, dict) or not parsed.get("access_token"):
        raise RuntimeError(f"OAuth token exchange failed ({status}): {text[:180]}")
    return parsed


def _start_upstream_oauth(uid: str, tool_payload: Dict[str, Any], headers: Optional[Dict[str, str]]) -> str:
    mcp_url = str(tool_payload.get("url") or "").strip()
    metadata = _discover_oauth_metadata(mcp_url)
    auth_endpoint = str(metadata.get("authorization_endpoint") or "")
    if urlparse(auth_endpoint).scheme != "https" or not urlparse(auth_endpoint).netloc:
        raise RuntimeError("OAuth authorization endpoint must be a public HTTPS URL")
    if urlparse(str(metadata.get("token_endpoint") or "")).scheme != "https":
        raise RuntimeError("OAuth token endpoint must be a public HTTPS URL")
    redirect_uri = f"{_base_url(headers)}/api/tenant/tools/oauth/callback"
    client = _register_upstream_client(metadata, redirect_uri)
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).decode("ascii").rstrip("=")
    state = secrets.token_urlsafe(24)
    scopes = metadata.get("scopes_supported") or []
    if isinstance(scopes, list):
        scope = " ".join(str(s).strip() for s in scopes if str(s).strip())
    else:
        scope = str(scopes or "").strip()
    pending = {
        "state": state,
        "uid": uid,
        "tool": tool_payload,
        "createdAt": time.time(),
        "used": False,
        "redirectUri": redirect_uri,
        "tokenEndpoint": str(metadata.get("token_endpoint")),
        "clientId": client["clientId"],
        "clientSecret": client["clientSecret"],
        "authMethod": client["authMethod"],
        "codeVerifier": verifier,
        "resource": str(metadata.get("resource") or mcp_url),
        "scope": scope,
    }
    _UPSTREAM_OAUTH_PENDING[state] = pending
    core._db_save_state(f"upstream_oauth:{state}", pending)
    params = {
        "response_type": "code",
        "client_id": client["clientId"],
        "redirect_uri": redirect_uri,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": state,
    }
    if scope:
        params["scope"] = scope
    if pending["resource"]:
        params["resource"] = pending["resource"]
    sep = "&" if "?" in auth_endpoint else "?"
    return auth_endpoint + sep + urlencode(params)


def _oauth_callback_page(message: str, ok: bool = False, redirect: str = "") -> Tuple[int, Dict[str, str], bytes]:
    safe = html.escape(message)
    script = f"<script>setTimeout(function(){{location.replace('{redirect}')}},600)</script>" if redirect else ""
    link = f'<a href="{redirect or "/console#mcp"}">Continue to console</a>'
    markup = (
        "<!DOCTYPE html><html><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<title>DAM WhatsApp Agent</title><style>body{font:15px/1.5 system-ui,sans-serif;background:#f8fafc;color:#0b1220;"
        "display:grid;place-items:center;min-height:100vh;margin:0;padding:20px}.card{max-width:520px;background:#fff;border:1px solid #e2e8f0;"
        "border-radius:20px;padding:26px;box-shadow:0 20px 50px -30px rgba(15,23,42,.3)}h1{font-size:18px;margin:0 0 8px}"
        "a{color:#0f9d73;font-weight:700}</style></head><body><div class='card'>"
        f"<h1>{'Connected' if ok else 'Could not connect'}</h1><p>{safe}</p><p>{link}</p></div>{script}</body></html>"
    )
    return _html_response(200, markup)


def _handle_upstream_oauth_callback(query: Dict[str, List[str]]) -> Tuple[int, Dict[str, str], bytes]:
    state = str((query.get("state") or [""])[0]).strip()
    pending = _UPSTREAM_OAUTH_PENDING.get(state)
    if pending is None:
        loaded = core._db_load_state(f"upstream_oauth:{state}") if state else None
        pending = loaded if isinstance(loaded, dict) else None
    if not pending or pending.get("used") or time.time() - float(pending.get("createdAt") or 0) > 900:
        return _oauth_callback_page("This sign-in link is invalid or has expired. Please try adding the connection again.")
    if query.get("error"):
        detail = str((query.get("error_description") or query.get("error") or ["Authorization failed"])[0])
        return _oauth_callback_page(f"Authorization was cancelled or failed: {detail}")
    code = str((query.get("code") or [""])[0]).strip()
    if not code:
        return _oauth_callback_page("The OAuth provider did not return an authorization code.")
    _UPSTREAM_OAUTH_PENDING.pop(state, None)
    pending["used"] = True
    core._db_save_state(f"upstream_oauth:{state}", pending)
    try:
        token_data = _oauth_token_request(
            str(pending.get("tokenEndpoint") or ""),
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": str(pending.get("redirectUri") or ""),
                "code_verifier": str(pending.get("codeVerifier") or ""),
                "resource": str(pending.get("resource") or ""),
            },
            str(pending.get("clientId") or ""),
            str(pending.get("clientSecret") or ""),
            str(pending.get("authMethod") or "none"),
        )
    except Exception as exc:
        return _oauth_callback_page(str(exc)[:300])
    uid = str(pending.get("uid") or "")
    tenant = get_tenant(uid)
    tool = dict(pending.get("tool") or {})
    access_token = str(token_data.get("access_token") or "")
    refresh_token = str(token_data.get("refresh_token") or "")
    expires_in = token_data.get("expires_in")
    try:
        expires_at = time.time() + float(expires_in) if expires_in else 0.0
    except (TypeError, ValueError):
        expires_at = 0.0
    tool.update({
        "id": f"tool_{secrets.token_hex(5)}",
        "type": "mcp",
        "auth": "oauth",
        "authValue": security.encrypt_secret(access_token),
        "oauthRefreshToken": security.encrypt_secret(refresh_token) if refresh_token else "",
        "oauthExpiresAt": expires_at,
        "oauthTokenEndpoint": str(pending.get("tokenEndpoint") or ""),
        "oauthClientId": str(pending.get("clientId") or ""),
        "oauthClientSecret": security.encrypt_secret(pending.get("clientSecret") or "") if pending.get("clientSecret") else "",
        "oauthClientAuthMethod": str(pending.get("authMethod") or "none"),
        "oauthResource": str(pending.get("resource") or ""),
        "enabled": True,
        "inLink": True,
        "status": "ok",
        "toolCount": 0,
        "cacheAt": 0,
        "createdAt": time.time(),
    })
    list_error = ""
    try:
        tools_list = tool_layer.mcp_list_tools(_tool_spec(tool, tenant))
        tool["tools"] = tools_list
        tool["toolCount"] = len(tools_list)
        tool["cacheAt"] = time.time()
    except Exception as exc:
        tool["tools"] = []
        tool["toolCount"] = 0
        tool["status"] = "error"
        list_error = str(exc)[:200]
    tenant.setdefault("tools", []).append(tool)
    save_tenant(uid, tenant)
    if list_error:
        return _oauth_callback_page(
            f"Signed in, but the server did not return its tools yet: {list_error}. You can press Test in the console.",
            ok=True, redirect="/console#mcp",
        )
    return _oauth_callback_page("OAuth connection complete. Opening your console…", ok=True, redirect="/console#mcp")


def _refresh_tool_oauth(tenant: Dict[str, Any], tool: Dict[str, Any]) -> None:
    if str(tool.get("auth") or "").lower() != "oauth":
        return
    endpoint = str(tool.get("oauthTokenEndpoint") or "").strip()
    refresh_token = security.decrypt_secret(tool.get("oauthRefreshToken"))
    if not endpoint or not refresh_token:
        return
    expires_at = float(tool.get("oauthExpiresAt") or 0)
    if not expires_at or expires_at > time.time() + 30:
        return
    client_secret = security.decrypt_secret(tool.get("oauthClientSecret"))
    try:
        token_data = _oauth_token_request(
            endpoint,
            {
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "resource": str(tool.get("oauthResource") or ""),
            },
            str(tool.get("oauthClientId") or ""),
            client_secret,
            str(tool.get("oauthClientAuthMethod") or "none"),
        )
    except Exception as exc:
        raise RuntimeError(f"OAuth token refresh failed: {str(exc)[:220]}") from exc
    tool["authValue"] = security.encrypt_secret(str(token_data.get("access_token") or ""))
    if token_data.get("refresh_token"):
        tool["oauthRefreshToken"] = security.encrypt_secret(str(token_data.get("refresh_token")))
    expires_in = token_data.get("expires_in")
    try:
        tool["oauthExpiresAt"] = time.time() + float(expires_in) if expires_in else 0.0
    except (TypeError, ValueError):
        tool["oauthExpiresAt"] = 0.0
    uid = str(tenant.get("uid") or "")
    if uid:
        save_tenant(uid, tenant)


def _find_tool(tenant: Dict[str, Any], tool_id: str) -> Optional[Dict[str, Any]]:
    for tool in tenant.get("tools") or []:
        if tool.get("id") == tool_id:
            return tool
    return None


def _find_group(tenant: Dict[str, Any], group_id: str) -> Optional[Dict[str, Any]]:
    for group in tenant.get("groups") or []:
        if str(group.get("id")) == str(group_id):
            return group
    return None


# ---------------------------------------------------------------------------
# Tolerant group payload parser
# ---------------------------------------------------------------------------

_GROUP_JID_RE = re.compile(r"@(?:g\.us|newsletter|broadcast)$", re.IGNORECASE)
_MENTION_KEYS = ("mentioned", "mentions", "mentioned_ids", "mentionedIds", "mentionedJid", "mentioned_jids", "tagged", "tags")
_QUOTE_KEYS = ("quoted", "quote", "quoted_message", "quotedMessage", "quoted_message_id", "quotedMessageId", "quoted_id", "reply_to", "replyTo", "reply_to_message_id", "replyToMessageId", "stanzaId")


def _walk_dicts(value: Any, depth: int = 0):
    if not isinstance(value, dict) or depth > 6:
        return
    yield value
    for key in ("data", "payload", "message", "key", "value", "context", "contextInfo", "quoted", "quotedMessage", "reply", "entry", "changes"):
        child = value.get(key)
        if isinstance(child, dict):
            yield from _walk_dicts(child, depth + 1)
        elif isinstance(child, list):
            for item in child[:3]:
                if isinstance(item, dict):
                    yield from _walk_dicts(item, depth + 1)
    if isinstance(value.get("messages"), list):
        for item in value["messages"][:2]:
            if isinstance(item, dict):
                yield from _walk_dicts(item, depth + 1)


def _is_group_jid(value: Any) -> bool:
    return isinstance(value, str) and bool(_GROUP_JID_RE.search(value.strip()))


def _extract_mentions(data: Dict[str, Any]) -> List[str]:
    found: List[str] = []
    for source in _walk_dicts(data):
        for key in _MENTION_KEYS:
            value = source.get(key)
            items: List[Any] = []
            if isinstance(value, (list, tuple)):
                items = list(value)
            elif isinstance(value, (str, int)):
                items = re.split(r"[\s,;]+", str(value))
            for item in items:
                if isinstance(item, dict):
                    item = item.get("id") or item.get("jid") or item.get("number") or ""
                text = str(item or "").strip()
                if text and text not in found:
                    found.append(text)
    return found


def _extract_quoted_id(data: Dict[str, Any]) -> str:
    for source in _walk_dicts(data):
        for key in _QUOTE_KEYS:
            value = source.get(key)
            if isinstance(value, dict):
                for sub in ("id", "wamid", "message_id", "messageId", "stanzaId"):
                    if value.get(sub):
                        return str(value.get(sub)).strip()
                # quoted_message is sometimes a string under "message"
                for sub in ("text", "body", "message"):
                    if isinstance(value.get(sub), (str, int)) and key in ("quoted", "quote"):
                        # Not an id, skip; quoted id may live next to it.
                        continue
            elif isinstance(value, (str, int)) and str(value).strip():
                text = str(value).strip()
                # Plain text quote values without an id are ignored only when
                # the key clearly expects an id.
                if key in ("quoted", "quote", "quoted_message", "quotedMessage") and " " in text:
                    continue
                return text
    return ""


def parse_group_message(data: Dict[str, Any]) -> Dict[str, Any]:
    """Best-effort parser for flat, envelope and Meta-shaped group payloads."""
    result: Dict[str, Any] = {
        "groupId": "", "groupName": "", "senderId": "", "senderName": "",
        "messageId": "", "text": "", "mentions": [], "quotedId": "", "fromMe": False,
        "isGroup": False, "realPhone": "",
    }
    if not isinstance(data, dict):
        return result
    sources = list(_walk_dicts(data))
    for source in sources:
        for key in ("from_me", "fromMe", "isFromMe", "is_from_me", "outgoing"):
            if source.get(key) is True:
                result["fromMe"] = True
        direction = str(source.get("direction") or "").strip().lower()
        if direction in ("out", "outgoing", "sent"):
            result["fromMe"] = True
        if source.get("fromMe") is True:
            result["fromMe"] = True

    # Group id
    group_candidates: List[Any] = []
    explicit_group_keys = ("group_id", "groupId", "group_jid", "groupJid", "chat_id", "chatId", "remote_jid", "remoteJid", "chat")
    for source in sources:
        for key in explicit_group_keys:
            if source.get(key):
                group_candidates.append((source.get(key), True))
        for key in ("from", "sender", "to", "recipient", "jid", "participant"):
            if source.get(key):
                group_candidates.append((source.get(key), False))
    group_id = ""
    for value, explicit in group_candidates:
        if isinstance(value, dict):
            value = value.get("id") or value.get("jid") or ""
        text = str(value or "").strip()
        if _is_group_jid(text):
            group_id = text
            break
    if not group_id:
        for source in sources:
            if any(source.get(k) is True for k in ("is_group", "isGroup", "is_group_chat", "isGroupChat")):
                for key in ("group_id", "groupId", "chat_id", "chatId", "from", "jid"):
                    if source.get(key):
                        group_id = str(source.get(key)).strip()
                        break
            if group_id:
                break
    result["groupId"] = group_id
    result["isGroup"] = bool(group_id)

    # Sender: explicit participant fields first, then contact/from when not the group
    sender = ""
    for source in sources:
        for key in ("participant", "author", "sender_id", "senderId", "participantPn", "participant_pn", "sender"):
            value = source.get(key)
            if isinstance(value, dict):
                value = value.get("id") or value.get("jid") or value.get("phone") or ""
            text = str(value or "").strip()
            if text and not _is_group_jid(text) and text != group_id:
                sender = text
                break
        if sender:
            break
    if not sender:
        for source in sources:
            contact = source.get("contact")
            if isinstance(contact, dict):
                text = str(contact.get("id") or contact.get("phone") or contact.get("number") or "").strip()
                if text and not _is_group_jid(text):
                    sender = text
                    break
            for key in ("from", "number", "phone", "user"):
                value = source.get(key)
                if isinstance(value, dict):
                    value = value.get("id") or value.get("phone") or ""
                text = str(value or "").strip()
                if text and not _is_group_jid(text) and text not in ("", group_id):
                    sender = text
                    break
            if sender:
                break
    result["senderId"] = sender
    for source in sources:
        for key in ("sender_name", "senderName", "push_name", "pushName", "name", "notify"):
            if source.get(key):
                result["senderName"] = str(source.get(key))[:120]
                break
        if result["senderName"]:
            break

    # Text + message id
    text = ""
    message_id = ""
    for source in sources:
        for key in ("message_id", "messageId", "wamid"):
            if source.get(key):
                message_id = str(source.get(key)).strip()
                break
        if message_id:
            break
    for source in sources:
        msg = source.get("message")
        if isinstance(msg, str) and msg.strip() and not text:
            text = msg
        if isinstance(msg, dict):
            mid = msg.get("wamid") or msg.get("message_id") or msg.get("id")
            if mid and not message_id:
                message_id = str(mid).strip()
            for key in ("text", "body", "caption", "transcript"):
                value = msg.get(key)
                if isinstance(value, dict):
                    value = value.get("body") or value.get("text") or ""
                if isinstance(value, str) and value.strip() and not text:
                    text = value
                    break
        for key in ("text", "body", "caption", "transcript"):
            value = source.get(key)
            if isinstance(value, dict):
                value = value.get("body") or value.get("text") or ""
            if isinstance(value, str) and value.strip() and not text:
                text = value
        if not message_id and source.get("id") and not any(k in source for k in ("event", "type")):
            message_id = str(source.get("id")).strip()
        if not message_id and source.get("id") and source.get("message") is not None:
            message_id = str(source.get("id")).strip()
    result["text"] = str(text or "").strip()
    result["messageId"] = message_id
    result["mentions"] = _extract_mentions(data)
    result["quotedId"] = _extract_quoted_id(data)
    result["realPhone"] = _extract_real_phone(data, result["senderId"])
    return result


# ---------------------------------------------------------------------------
# Private-chat allow-list, phone normalisation and LID resolution
# ---------------------------------------------------------------------------

_PHONE_FIELD_KEYS = {
    "sender_pn", "senderpn", "participant_pn", "participantpn",
    "participant_alt", "participantalt", "remotejidalt", "remote_jid_alt",
    "phone", "phone_number", "phonenumber", "pn", "msisdn", "mobile",
    "real_number", "realnumber", "actual_number", "actualnumber",
    "contact_phone", "contactphone", "sender_phone", "senderphone",
    "from_phone", "fromphone", "user_phone", "userphone", "author_pn", "authorpn",
}


def _normalise_phone_number(value: Any) -> str:
    """Return digits (country code included) for 8..15 digit numbers, else ""."""
    text = str(value or "").strip()
    if not text or re.search(r"[A-Za-z]", text):
        return ""
    digits = re.sub(r"\D", "", text)
    if 8 <= len(digits) <= 15:
        return digits
    return ""


def _is_lid_sender(raw: Any) -> bool:
    text = str(raw or "").strip().lower()
    if not text:
        return False
    if "@lid" in text:
        return True
    if "@" in text:
        # Explicit WhatsApp phone JIDs are phone numbers, not LIDs.
        domain = text.rsplit("@", 1)[-1]
        return domain not in ("s.whatsapp.net", "c.us")
    digits = re.sub(r"\D", "", text)
    # WhatsApp LIDs arrive as bare 14-15 digit identifiers.
    return text.isdigit() and len(digits) in (14, 15)


def _phone_from_raw_sender(raw: Any) -> str:
    text = str(raw or "").strip()
    if not text or "@lid" in text.lower():
        return ""
    if "@" in text:
        local, _, domain = text.partition("@")
        if domain.lower() not in ("s.whatsapp.net", "c.us"):
            return ""
        digits = re.sub(r"\D", "", local.split(":")[0])
        return digits if 8 <= len(digits) <= 15 else ""
    if text.isdigit() and len(text) in (14, 15):
        return ""
    return _normalise_phone_number(text)


def _deep_dicts(value: Any, depth: int = 0):
    if depth > 8:
        return
    if isinstance(value, dict):
        yield value
        for child in value.values():
            if isinstance(child, (dict, list)):
                yield from _deep_dicts(child, depth + 1)
    elif isinstance(value, list):
        for item in value[:25]:
            if isinstance(item, (dict, list)):
                yield from _deep_dicts(item, depth + 1)


def _phone_from_candidate(value: Any, exclude_digits: str = "") -> str:
    if isinstance(value, dict):
        for key in ("phone", "number", "pn", "jid", "id"):
            got = _phone_from_candidate(value.get(key), exclude_digits)
            if got:
                return got
        return ""
    if not isinstance(value, (str, int, float)):
        return ""
    text = str(value).strip()
    if not text or "@lid" in text.lower():
        return ""
    if "@" in text:
        local, _, domain = text.partition("@")
        if domain.lower() not in ("s.whatsapp.net", "c.us"):
            return ""
        text = local.split(":")[0]
    digits = re.sub(r"\D", "", text)
    if not (8 <= len(digits) <= 15):
        return ""
    if exclude_digits and digits == exclude_digits:
        return ""
    return digits


def _extract_real_phone(data: Any, sender_raw: Any) -> str:
    """Look for an explicit real phone field alongside a possible LID sender."""
    sender_text = str(sender_raw or "").strip()
    exclude = re.sub(r"\D", "", sender_text) if _is_lid_sender(sender_text) else ""
    for source in _deep_dicts(data):
        for key, value in source.items():
            lk = str(key).strip().lower()
            if lk in _PHONE_FIELD_KEYS:
                phone = _phone_from_candidate(value, exclude)
                if phone:
                    return phone
        contact = source.get("contact")
        if isinstance(contact, dict):
            for key in ("phone", "number", "pn", "jid", "id"):
                phone = _phone_from_candidate(contact.get(key), exclude)
                if phone:
                    return phone
    return ""


def _find_phone_for_lid(payload: Any, lid_digits: str, raw_lid: str) -> str:
    """Best-effort extraction of a phone number mapped to a LID in WaGate JSON."""
    if not lid_digits:
        return ""
    raw_lid = str(raw_lid or "").strip()
    if isinstance(payload, dict):
        for key, value in payload.items():
            key_text = str(key).strip()
            key_match = (
                key_text.lower() == raw_lid.lower()
                or re.sub(r"\D", "", key_text) == lid_digits
            )
            if key_match:
                phone = _phone_from_candidate(value, lid_digits)
                if phone:
                    return phone
    for item in _deep_dicts(payload):
        matched = False
        for key, value in item.items():
            if str(key).strip().lower() == "lid" and value is not None:
                text = str(value).strip().lower()
                if text == raw_lid.lower() or re.sub(r"\D", "", text) == lid_digits:
                    matched = True
                    break
            if isinstance(value, (str, int)) and str(value).strip():
                text = str(value).strip().lower()
                if text == raw_lid.lower() or (
                    "@lid" in text and re.sub(r"\D", "", text) == lid_digits
                ):
                    matched = True
                    break
        if not matched:
            continue
        # Prefer explicit phone fields, then phone-style JIDs in the same record.
        for key, value in item.items():
            lk = str(key).strip().lower()
            if lk in _PHONE_FIELD_KEYS or lk in ("jid", "phone", "number", "pn", "id"):
                phone = _phone_from_candidate(value, lid_digits)
                if phone:
                    return phone
        for value in item.values():
            if isinstance(value, str) and "@" in value:
                phone = _phone_from_candidate(value, lid_digits)
                if phone:
                    return phone
    return ""


def _resolve_lid_to_phone(tenant: Dict[str, Any], raw_lid: str) -> str:
    """Resolve a WaGate LID to a real phone using documented device endpoints."""
    wa = tenant.get("whatsapp") or {}
    base = str(wa.get("wagateUrl") or DEFAULT_WAGATE_URL).strip().rstrip("/")
    token = _whatsapp_token(tenant)
    device = str(wa.get("deviceId") or "").strip()
    lid_digits = re.sub(r"\D", "", str(raw_lid or ""))
    if not token or not device or not lid_digits:
        return ""
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    dev = quote(device, safe="")
    # 1) Address book records often carry both jid (phone) and lid.
    try:
        response = core.requests.get(f"{base}/devices/{dev}/contacts", headers=headers, timeout=4)
        if getattr(response, "ok", False):
            found = _find_phone_for_lid(response.json(), lid_digits, raw_lid)
            if found:
                return found
    except Exception:
        pass
    # 2) The documented check endpoint returns the canonical JID/number.
    try:
        response = core.requests.get(
            f"{base}/devices/{dev}/check?number={quote(lid_digits, safe='')}",
            headers=headers, timeout=4,
        )
        if getattr(response, "ok", False):
            data = response.json()
            if isinstance(data, dict):
                for key in ("number", "jid", "pn", "phone", "resolved"):
                    phone = _phone_from_candidate(data.get(key), lid_digits)
                    if phone:
                        return phone
    except Exception:
        pass
    return ""


def _resolve_sender_phone(tenant: Dict[str, Any], parsed: Dict[str, Any]) -> Dict[str, Any]:
    """Return {phone, lid, source, error} without ever guessing from a LID."""
    raw = str(parsed.get("senderId") or "").strip()
    if _is_lid_sender(raw):
        lid_digits = re.sub(r"\D", "", raw)
        alt = str(parsed.get("realPhone") or "").strip()
        if alt:
            return {"phone": alt, "lid": raw, "source": "payload", "error": ""}
        resolved = _resolve_lid_to_phone(tenant, raw)
        if resolved:
            return {"phone": resolved, "lid": raw, "source": "wagate", "error": ""}
        return {
            "phone": "", "lid": raw, "source": "",
            "error": "Sender LID could not be resolved to a real phone number",
        }
    phone = _phone_from_raw_sender(raw)
    if phone:
        return {"phone": phone, "lid": "", "source": "sender", "error": ""}
    alt = str(parsed.get("realPhone") or "").strip()
    if alt:
        return {"phone": alt, "lid": "", "source": "payload", "error": ""}
    return {
        "phone": "", "lid": "", "source": "",
        "error": "Sender phone number is missing or invalid",
    }


def _public_private_chat(tenant: Dict[str, Any]) -> Dict[str, Any]:
    cfg = tenant.get("privateChat") or {}
    numbers = []
    for item in cfg.get("numbers") or []:
        if isinstance(item, dict) and item.get("number"):
            numbers.append({
                "number": str(item.get("number")),
                "name": str(item.get("name") or ""),
                "sources": [str(s) for s in (item.get("sources") or [])],
            })
    return {
        "enabled": bool(cfg.get("enabled")),
        "limitGroups": bool(cfg.get("limitGroups")),
        "numbers": numbers,
    }


def _allowed_number_set(tenant: Dict[str, Any]) -> set:
    cfg = tenant.get("privateChat") or {}
    out = set()
    for item in cfg.get("numbers") or []:
        if isinstance(item, dict):
            number = _normalise_phone_number(item.get("number"))
            if number:
                out.add(number)
        else:
            number = _normalise_phone_number(item)
            if number:
                out.add(number)
    return out


def _log_ignored_not_allowed(uid: str, number: Any, reason: str, event_type: str = "") -> None:
    """Write a privacy-safe event: number + reason only, never message text."""
    number_text = str(number or "")
    core._safe_record_wagate_event(
        uid,
        status="ignored: not allowed",
        reason=reason,
        sender=number_text,
        number=number_text,
        eventType=str(event_type or ""),
        ignored=True,
    )


# ---------------------------------------------------------------------------
# Rate limits + group context
# ---------------------------------------------------------------------------

def _rate_allows(tenant: Dict[str, Any], person: str, group: str) -> Tuple[bool, str, bool]:
    """Return (allowed, notice, should_send_notice)."""
    cfg = tenant.get("model") or {}
    try:
        per_person = int(cfg.get("perPerson") or 0)
    except Exception:
        per_person = 0
    try:
        per_group = int(cfg.get("perGroup") or 0)
    except Exception:
        per_group = 0
    now = time.time()
    cutoff = now - 3600
    rate = tenant.setdefault("rate", {})
    pkey = f"person:{person}"
    gkey = f"group:{group}"
    p_list = [float(t) for t in rate.get(pkey, []) if float(t) > cutoff]
    g_list = [float(t) for t in rate.get(gkey, []) if float(t) > cutoff]
    hit = ""
    if per_person > 0 and len(p_list) >= per_person:
        hit = "person"
    elif per_group > 0 and len(g_list) >= per_group:
        hit = "group"
    if hit:
        bucket = int(now // 3600)
        notice_key = f"{hit}:{person if hit == 'person' else group}:{bucket}"
        notices = tenant.setdefault("rateNotices", {})
        if notices.get(notice_key):
            return False, "", False
        notices[notice_key] = now
        # Keep the notice map small.
        if len(notices) > 500:
            for key in list(notices.keys())[:-200]:
                notices.pop(key, None)
        text = (
            "You have reached the hourly question limit for this person. Please try again later."
            if hit == "person"
            else "This group has reached its hourly question limit. Please try again later."
        )
        return False, text, True
    p_list.append(now)
    g_list.append(now)
    rate[pkey] = p_list
    rate[gkey] = g_list
    return True, "", False


def _store_group_message(tenant: Dict[str, Any], parsed: Dict[str, Any]) -> None:
    now = time.time()
    cutoff = now - MAX_GROUP_CONTEXT_DAYS * 86400
    messages = [m for m in tenant.get("groupMessages", []) if float(m.get("ts") or 0) >= cutoff]
    messages.append({
        "id": parsed.get("messageId") or "",
        "groupId": parsed.get("groupId") or "",
        "senderId": parsed.get("senderId") or "",
        "senderName": parsed.get("senderName") or parsed.get("senderId") or "",
        "text": parsed.get("text") or "",
        "ts": now,
    })
    tenant["groupMessages"] = messages[-1500:]


def _recent_context(tenant: Dict[str, Any], group_id: str, limit: int = GROUP_CONTEXT_LIMIT) -> List[Dict[str, Any]]:
    now = time.time()
    cutoff = now - MAX_GROUP_CONTEXT_DAYS * 86400
    rows = [
        m for m in tenant.get("groupMessages", [])
        if m.get("groupId") == group_id and float(m.get("ts") or 0) >= cutoff
    ]
    return rows[-limit:]


def _remember_sent_id(tenant: Dict[str, Any], message_id: str) -> None:
    if not message_id:
        return
    sent = tenant.setdefault("sentIds", [])
    sent.append(str(message_id))
    if len(sent) > 1000:
        del sent[:-1000]


# ---------------------------------------------------------------------------
# WaGate helpers (tenant scoped)
# ---------------------------------------------------------------------------

def send_whatsapp(tenant: Dict[str, Any], to: str, text: str, device_id: Optional[str] = None) -> Dict[str, Any]:
    wa = tenant.get("whatsapp") or {}
    base = str(wa.get("wagateUrl") or DEFAULT_WAGATE_URL).rstrip("/")
    token = _whatsapp_token(tenant)
    device = str(device_id or wa.get("deviceId") or "").strip()
    if not token:
        return {"ok": False, "sent": False, "error": "WaGate token is missing"}
    if not device:
        return {"ok": False, "sent": False, "error": "No WaGate device ID configured"}
    target = core._wa_number(to)
    url = f"{base}/devices/{quote(device, safe='')}/messages"
    payload: Dict[str, Any] = {"to": target, "text": text}
    try:
        response = core.requests.post(
            url, json=payload,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json", "Accept": "application/json"},
            timeout=15,
        )
    except Exception as exc:
        return {"ok": False, "sent": False, "error": f"Could not reach WaGate: {str(exc)[:200]}"}
    if not getattr(response, "ok", getattr(response, "status_code", 500) < 400):
        detail = core._response_detail(response)
        return {"ok": False, "sent": False, "httpStatus": getattr(response, "status_code", 0),
                "error": f"WaGate send failed: {detail}"[:400]}
    try:
        data = response.json()
    except Exception:
        data = {}
    msg_id = ""
    if isinstance(data, dict):
        msg_id = str(data.get("id") or data.get("message_id") or data.get("messageId") or "")
        nested = data.get("data")
        if not msg_id and isinstance(nested, dict):
            msg_id = str(nested.get("id") or nested.get("message_id") or "")
    if msg_id:
        _remember_sent_id(tenant, msg_id)
    return {"ok": True, "sent": True, "messageId": msg_id, "deviceId": device, "to": target}


def _split_reply(text: str, limit: int = REPLY_CHUNK) -> List[str]:
    text = str(text or "").strip()
    if not text:
        return []
    if len(text) <= limit:
        return [text]
    chunks: List[str] = []
    remaining = text
    while len(remaining) > limit:
        cut = remaining.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = remaining.rfind(" ", 0, limit)
        if cut < limit // 2:
            cut = limit
        chunks.append(remaining[:cut].strip())
        remaining = remaining[cut:].strip()
    if remaining:
        chunks.append(remaining)
    return [c for c in chunks if c]


def _fetch_wagate_groups(base: str, token: str, device: str) -> List[Dict[str, Any]]:
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    urls = []
    if device:
        urls.append(f"{base.rstrip('/')}/devices/{quote(device, safe='')}/groups")
    urls.append(f"{base.rstrip('/')}/groups")
    for url in urls:
        try:
            response = core.requests.get(url, headers=headers, timeout=10)
            if not getattr(response, "ok", False):
                continue
            data = response.json()
        except Exception:
            continue
        raw = data
        if isinstance(data, dict):
            raw = data.get("groups") or data.get("data") or []
            if isinstance(raw, dict):
                raw = raw.get("groups") or []
        if not isinstance(raw, list):
            continue
        groups = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            gid = str(item.get("id") or item.get("jid") or item.get("groupId") or item.get("group_id") or "").strip()
            if not gid:
                continue
            groups.append({"id": gid, "name": str(item.get("name") or item.get("subject") or gid)[:160]})
        if groups:
            return groups
    return []


# ---------------------------------------------------------------------------
# Internal tool catalogue (tenant enabled tools only)
# ---------------------------------------------------------------------------

def _connection_tools(tool: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Return normalised tool descriptors stored on one tenant connection."""
    kind = str(tool.get("type") or "mcp")
    raw_tools = tool.get("tools") or []
    out: List[Dict[str, Any]] = []
    for raw in raw_tools:
        if not isinstance(raw, dict) or not raw.get("name"):
            continue
        if kind == "rest":
            read_only = str((raw.get("meta") or {}).get("method") or "GET").upper() == "GET"
        else:
            read_only = bool(tool.get("readOnly")) or bool(raw.get("readOnlyHint"))
        out.append({
            "name": str(raw.get("name")),
            "description": str(raw.get("description") or ""),
            "inputSchema": raw.get("inputSchema") or {"type": "object", "properties": {}},
            "readOnly": read_only,
            "raw": raw,
        })
    return out


def tenant_enabled_tools(tenant: Dict[str, Any], include_all_in_link: bool = False) -> List[Dict[str, Any]]:
    """All enabled tools across enabled tenant connections (internal descriptors)."""
    out: List[Dict[str, Any]] = []
    for conn in tenant.get("tools") or []:
        if not conn.get("enabled"):
            continue
        if include_all_in_link and not conn.get("inLink"):
            continue
        for desc in _connection_tools(conn):
            out.append({
                "name": desc["name"],
                "description": desc["description"],
                "inputSchema": desc["inputSchema"],
                "readOnly": desc["readOnly"],
                "sourceId": conn.get("id"),
                "sourceName": conn.get("name") or "",
                "kind": str(conn.get("type") or "mcp"),
                "raw": desc["raw"],
                "gatewayName": None,
            })
    return out


def execute_internal_tool(tenant: Dict[str, Any], descriptor: Dict[str, Any], args: Dict[str, Any]) -> Dict[str, Any]:
    kind = str(descriptor.get("kind") or "mcp")
    if kind == "gmail":
        return gmail.execute_gmail_tool(
            tenant, str(descriptor.get("rawName") or descriptor.get("name") or ""), args or {},
        )
    conn = _find_tool(tenant, str(descriptor.get("sourceId") or ""))
    if not conn or not conn.get("enabled"):
        return {"ok": False, "text": "Tool source is disabled or no longer exists"}
    kind = str(conn.get("type") or "mcp")
    try:
        if kind == "rest":
            result = tool_layer.call_rest_tool(descriptor.get("raw") or {}, args or {}, headers=_tool_headers(conn))
        else:
            result = tool_layer.mcp_call_tool(_tool_spec(conn, tenant), str((descriptor.get("raw") or {}).get("name") or descriptor.get("name")), args or {})
        return {"ok": bool(result.get("ok", True)), "text": str(result.get("text") or "")[:tool_layer.MAX_TOOL_RESULT_CHARS]}
    except Exception as exc:
        return {"ok": False, "text": f"Tool call failed: {str(exc)[:300]}"}


def _agent_tool_bundle(tenant: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], Dict[str, Dict[str, Any]]]:
    descriptors = tenant_enabled_tools(tenant)
    # OpenAI function names must be unique.
    counts: Dict[str, int] = {}
    for desc in descriptors:
        counts[desc["name"]] = counts.get(desc["name"], 0) + 1
    openai_tools: List[Dict[str, Any]] = []
    name_map: Dict[str, Dict[str, Any]] = {}
    for desc in descriptors:
        base = _slug(desc["name"], "tool")
        call_name = base
        if counts[desc["name"]] > 1:
            call_name = f"{_slug(desc['sourceName'] or desc['sourceId'])}__{base}"[:64]
        suffix = 2
        while call_name in name_map:
            call_name = f"{base}_{suffix}"[:64]
            suffix += 1
        desc = dict(desc)
        desc["callName"] = call_name
        name_map[call_name] = desc
        openai_tools.append(tool_layer.to_openai_tool(desc, call_name))
    return openai_tools, name_map


# ---------------------------------------------------------------------------
# Agent loop (NVIDIA OpenAI-compatible function calling)
# ---------------------------------------------------------------------------

class AgentError(RuntimeError):
    pass


def _system_prompt(tenant: Dict[str, Any], user: Optional[Dict[str, Any]] = None,
                   tools: Optional[List[Dict[str, Any]]] = None,
                   knowledge_chunks: Optional[List[Dict[str, Any]]] = None,
                   question: Optional[str] = None,
                   now=None) -> str:
    """Layered system prompt (core rules -> WhatsApp style -> profile ->
    date cheat sheet -> retrieved knowledge -> tool hints)."""
    return prompt_layers.build_system_prompt(
        tenant,
        user=user,
        tools=tools,
        knowledge_chunks=knowledge_chunks,
        question=question,
        now=now,
    )


# ---------------------------------------------------------------------------
# Safe built-in calculate tool (ast-based, no eval).
# -------------------------------------------------------------------------__

_ALLOWED_CALC_NODES = {
    ast.Expression, ast.BinOp, ast.UnaryOp, ast.Constant, ast.Load,
    ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Mod, ast.Pow, ast.USub, ast.UAdd,
    ast.Call, ast.Name, ast.Tuple, ast.List,
}
_ALLOWED_CALC_FUNCS = {
    "round": round, "min": min, "max": max, "sum": sum, "abs": abs,
}


def _safe_eval_expr(node: ast.AST) -> Any:
    if isinstance(node, ast.Expression):
        return _safe_eval_expr(node.body)
    if isinstance(node, ast.Constant):
        if isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            return node.value
        raise ValueError("Only numbers are allowed in calculate.")
    if isinstance(node, ast.BinOp):
        left = _safe_eval_expr(node.left)
        right = _safe_eval_expr(node.right)
        op = type(node.op)
        ops = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
               ast.Div: operator.truediv, ast.Mod: operator.mod, ast.Pow: operator.pow}
        if op not in ops:
            raise ValueError("Operator not allowed in calculate.")
        return ops[op](left, right)
    if isinstance(node, ast.UnaryOp):
        operand = _safe_eval_expr(node.operand)
        if isinstance(node.op, ast.UAdd):
            return +operand
        if isinstance(node.op, ast.USub):
            return -operand
        raise ValueError("Unary operator not allowed in calculate.")
    if isinstance(node, ast.Name):
        func = _ALLOWED_CALC_FUNCS.get(node.id)
        if func is None:
            raise ValueError(f"Name not allowed in calculate: {node.id}")
        return func
    if isinstance(node, ast.Call):
        func = _safe_eval_expr(node.func)
        if not callable(func) or func not in _ALLOWED_CALC_FUNCS.values():
            raise ValueError("Only round/min/max/sum/abs are allowed in calculate.")
        args = [_safe_eval_expr(a) for a in node.args]
        if node.keywords:
            raise ValueError("Keyword arguments are not allowed in calculate.")
        return func(*args)
    if isinstance(node, (ast.Tuple, ast.List)):
        return [_safe_eval_expr(e) for e in node.elts]
    raise ValueError(f"Expression part not allowed in calculate: {type(node).__name__}")


def calculate(expression: str) -> Dict[str, Any]:
    """Evaluate a single safe arithmetic expression."""
    try:
        tree = ast.parse(str(expression), mode="eval")
    except SyntaxError as exc:
        return {"ok": False, "text": f"calculate: invalid expression ({exc})"}
    try:
        result = _safe_eval_expr(tree)
    except Exception as exc:
        return {"ok": False, "text": f"calculate: {exc}"}
    if isinstance(result, float) and result.is_integer():
        result = int(result)
    return {"ok": True, "text": str(result)}


# ---------------------------------------------------------------------------
# Per-tenant tool retrieval index (RAG over tools).
# ---------------------------------------------------------------------------

def _tool_index_key(uid: str) -> str:
    return str(uid)


def _tool_descriptor_from_conn(tenant: Dict[str, Any], conn: Dict[str, Any],
                               group_id: Optional[str], number: Optional[str]) -> Optional[Dict[str, Any]]:
    """Build an internal tool descriptor for a connection, honouring access control."""
    if not conn.get("enabled"):
        return None
    source_id = str(conn.get("id") or "")
    if not _source_allowed(tenant, source_id, group_id, number):
        return None
    kind = str(conn.get("type") or "mcp")
    for raw in (conn.get("tools") or []):
        desc = {
            "name": str(raw.get("name") or "").strip(),
            "description": str(raw.get("description") or "").strip(),
            "inputSchema": raw.get("inputSchema") or {"type": "object", "properties": {}},
            "readOnly": bool(conn.get("readOnly", True)),
            "sourceId": source_id,
            "sourceName": str(conn.get("name") or source_id),
            "kind": kind,
            "raw": raw,
            "note": str(conn.get("notes") or ""),
        }
        if desc["name"]:
            yield desc


def _builtin_tools(tenant: Dict[str, Any], group_id: Optional[str], number: Optional[str],
                   agent_id: Optional[str] = None) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    calc = dict(_CALCULATE_TOOL)
    calc["note"] = "Built-in arithmetic. Use for cost per lead, totals, averages."
    out.append(calc)
    if _gmail_enabled_for_agent(tenant, agent_id):
        for definition in gmail.gmail_tool_definitions():
            out.append({
                "name": str(definition.get("name") or ""),
                "description": str(definition.get("description") or ""),
                "inputSchema": definition.get("inputSchema") or {"type": "object", "properties": {}},
                "readOnly": bool(definition.get("readOnly")),
                "sourceId": "__gmail__",
                "sourceName": "Gmail",
                "kind": "gmail",
                "raw": definition,
                "rawName": str(definition.get("rawName") or definition.get("name") or ""),
                "note": "Built-in Gmail tool for the connected account(s).",
            })
    return out


def _gmail_enabled_for_agent(tenant: Dict[str, Any], agent_id: Optional[str]) -> bool:
    cfg = tenant.get("gmail") or {}
    if not cfg.get("enabled"):
        return False
    agents = [str(a) for a in (cfg.get("agents") or ["recruiter", "freelance"])]
    if agent_id is not None and agent_id not in agents:
        return False
    if gmail_store is None:
        return False
    uid = str(tenant.get("uid") or "")
    if not uid:
        return False
    try:
        return bool(gmail_store.list_accounts(uid))
    except Exception:
        return False


def _descriptor_allowed_for_agent(tenant: Dict[str, Any], desc: Dict[str, Any],
                                  agent_id: Optional[str]) -> bool:
    if str(desc.get("sourceId") or "") != "__gmail__":
        return True
    return _gmail_enabled_for_agent(tenant, agent_id)


def _all_tool_descriptors(tenant: Dict[str, Any], group_id: Optional[str],
                          number: Optional[str], agent_id: Optional[str] = None) -> List[Dict[str, Any]]:
    out = list(_builtin_tools(tenant, group_id, number, agent_id))
    for conn in tenant.get("tools") or []:
        for desc in _tool_descriptor_from_conn(tenant, conn, group_id, number):
            out.append(desc)
    return out


def _invalidate_tool_index(uid: str) -> None:
    _TOOL_INDEX_MEMORY.pop(str(uid), None)


def _chunk_text(title: str, text: str, source: str, size: int = 800, overlap: int = 100) -> List[Dict[str, Any]]:
    """Split text into chunks of ~size chars with overlap. Keeps title/source."""
    text = str(text)
    chunks: List[Dict[str, Any]] = []
    if not text:
        return chunks
    start = 0
    index = 0
    while start < len(text):
        piece = text[start:start + size]
        chunks.append({
            "id": f"chunk_{secrets.token_hex(4)}_{index}",
            "title": title,
            "source": source,
            "chunkNo": index,
            "text": piece,
        })
        index += 1
        if start + size >= len(text):
            break
        start = start + size - overlap
        if start < 0:
            start = 0
    return chunks



def _rebuild_tool_index(uid: str, tenant: Dict[str, Any], force: bool = None) -> rag_store.Store:
    """Build (or reuse) the per-tenant tool retrieval index."""
    entry = _TOOL_INDEX_MEMORY.get(str(uid))
    now = time.time()
    if entry and force is not True and (now - float(entry.get("at", 0))) < 60:
        return entry["store"]
    store = rag_store.Store(str(uid))
    for desc in _all_tool_descriptors(tenant, None, None, None):
        text = f"{desc['name']} {desc['description']} source={desc['sourceName']} note={desc.get('note','')}"
        store.add(desc["name"], text, metadata={
            "sourceId": desc["sourceId"],
            "sourceName": desc["sourceName"],
            "kind": desc["kind"],
            "note": desc.get("note", ""),
        })
    _TOOL_INDEX_MEMORY[str(uid)] = {"store": store, "at": now}
    return store


def retrieve_tools(tenant: Dict[str, Any], question: str,
                   context_messages: Optional[List[Dict[str, Any]]] = None,
                   group_id: Optional[str] = None, number: Optional[str] = None,
                   agent_id: Optional[str] = None) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Retrieve tools for a question, honouring source and agent permissions."""
    """Retrieve the top tools for a question, honouring access control and agent permissions."""
    uid = str(tenant.get("uid") or "")
    # Rebuild index when tools changed (cheap: small store).
    store = _rebuild_tool_index(uid, tenant)

    context_text = " ".join(str((m or {}).get("text") or "") for m in (context_messages or [])[-5:])
    query = (str(question) + " " + context_text).strip()

    # Embed the query; fall back to BM25 if embeddings unavailable.
    query_vector = None
    try:
        vecs = rag_store.embed_texts([query])
        if vecs:
            query_vector = vecs[0]
    except Exception:
        query_vector = None

    # Retrieve a wider set, then apply access control per (group, number).
    raw = store.search(query, top_k=TOOL_RETRIEVAL_TOP, query_vector=query_vector)
    offered = []
    descriptors: List[Dict[str, Any]] = []
    seen_names = set()

    def add_desc(desc: Dict[str, Any], source_meta: Dict[str, Any]):
        name = desc["name"]
        if name in seen_names:
            return
        seen_names.add(name)
        descriptors.append(desc)
        offered.append({
            "name": name,
            "source": source_meta.get("sourceName") or source_meta.get("sourceId"),
            "kind": source_meta.get("kind"),
            "note": source_meta.get("note", ""),
        })

    has_knowledge = bool(tenant.get("knowledge"))
    for hit in raw:
        # When a knowledge base is attached (for example an uploaded resume),
        # avoid offering zero-relevance tools so personal questions are answered
        # from knowledge instead of random email/WhatsApp tools.
        if has_knowledge and float(hit.get("score") or 0.0) <= 0:
            continue
        meta = hit["metadata"]
        source_id = str(meta.get("sourceId") or "")
        if source_id == "__builtin__":
            continue
        if not _source_allowed(tenant, source_id, group_id, number):
            continue
        desc = _find_descriptor_by_name(tenant, hit["id"], group_id, number, agent_id)
        if desc and _descriptor_allowed_for_agent(tenant, desc, agent_id):
            add_desc(desc, meta)

    # Always include built-ins (calculate and Gmail) last so tenant tool order is stable.
    for desc in _builtin_tools(tenant, group_id, number, agent_id):
        add_desc(desc, {"sourceId": "__builtin__", "sourceName": "built-in", "kind": "builtin", "note": desc.get("note", "")})

    return descriptors, offered


def _find_descriptor_by_name(tenant: Dict[str, Any], name: str,
                             group_id: Optional[str], number: Optional[str],
                             agent_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    for desc in _all_tool_descriptors(tenant, group_id, number, agent_id):
        if desc["name"] == name:
            if str(desc.get("sourceId") or "") == "__gmail__":
                if not _gmail_enabled_for_agent(tenant, agent_id):
                    return None
            return desc
    return None


def _source_allowed(tenant: Dict[str, Any], source_id: str,
                    group_id: Optional[str], number: Optional[str]) -> bool:
    """Access control: source allowed for this group/number ('*' = all)."""
    if str(source_id) == "__builtin__":
        return True
    allowed = _effective_sources(tenant, group_id, number)
    if "*" in allowed:
        return True
    return source_id in allowed


def _effective_sources(tenant: Dict[str, Any], group_id: Optional[str],
                       number: Optional[str]) -> set:
    """Sources allowed for this group/number ('*' = all).

    A direct owner /ask call (group_id=None and number=None) is not a WhatsApp
    group or private number, so it keeps full access. WhatsApp groups/numbers
    default to none until the owner picks sources.
    """
    if group_id is None and number is None:
        return {"*"}
    sources: set = set()
    if group_id:
        group = _find_group(tenant, group_id) or {}
        for s in (group.get("sources") or []):
            sources.add(str(s))
    if number:
        for item in (tenant.get("privateChat") or {}).get("numbers") or []:
            if str(item.get("number")) == str(number):
                for s in (item.get("sources") or []):
                    sources.add(str(s))
                break
    # Default: new groups have no sources -> empty set (owner must pick).
    return sources


# ---------------------------------------------------------------------------
# Knowledge base (RAG over documents) per tenant.
# ---------------------------------------------------------------------------

def _knowledge_store(tenant: Dict[str, Any]) -> rag_store.Store:
    uid = str(tenant.get("uid") or "")
    store = rag_store.Store(uid + ":knowledge")
    chunks = tenant.get("knowledge") or []
    for chunk in chunks:
        text = f"{chunk.get('title','')} {chunk.get('text','')}"
        vectors = rag_store.embed_texts([text])
        vector = vectors[0] if vectors else None
        store.add(str(chunk.get("id") or ""), text, vector=vector, metadata={
            "title": chunk.get("title", ""),
            "source": chunk.get("source", ""),
            "chunkNo": chunk.get("chunkNo", 0),
        })
    return store


def retrieve_knowledge(tenant: Dict[str, Any], question: str) -> List[Dict[str, Any]]:
    """Retrieve top knowledge chunks; only when the question looks knowledge-seeking."""
    knowledge = tenant.get("knowledge") or []
    if not knowledge:
        return []
    cheap = (str(question) or "").lower()
    triggers = (
        "policy", "price", "pricing", "procedure", "how do", "how to",
        "define", "definition", "means", "refund", "return", "terms",
        "company", "about", "what is", "guideline",
        # Resume / personal knowledge questions.
        "resume", "cv", "curriculum", "experience", "skill", "education",
        "project", "background", "qualification", "candidate", "profile",
        "bio", "career", "job", "worked", "studied", "university", "college",
        "degree", "certification", "achievement", "summary", "introduce",
        "who is", "who are", "who am", "what does", "what has", "where did",
        "where does", "when did", "years of experience", "tell me about",
    )
    if not any(t in cheap for t in triggers):
        return []
    store = _knowledge_store(tenant)
    query_vector = None
    try:
        vecs = rag_store.embed_texts([str(question)])
        if vecs:
            query_vector = vecs[0]
    except Exception:
        query_vector = None
    hits = store.search(str(question), top_k=KNOWLEDGE_TOP, query_vector=query_vector)
    out = []
    for hit in hits:
        if hit["score"] < KNOWLEDGE_THRESHOLD and not hit["metadata"].get("title"):
            continue
        chunk = next((c for c in knowledge if str(c.get("id")) == hit["id"]), None)
        if not chunk:
            continue
        out.append({
            "title": str(chunk.get("title") or "Untitled"),
            "text": str(chunk.get("text") or ""),
            "score": float(hit["score"]),
        })
    return out[:KNOWLEDGE_TOP]


# ---------------------------------------------------------------------------
# Per-group tool memory (for "and last week?" style follow-ups).
# ---------------------------------------------------------------------------

def _group_tool_memory(tenant: Dict[str, Any], group_key: str) -> List[Dict[str, Any]]:
    memory = tenant.setdefault("toolMemory", {})
    entries = memory.get(group_key) or []
    now = time.time()
    fresh = [e for e in entries if now - float(e.get("at", 0)) < TOOL_MEMORY_TTL]
    if len(fresh) != len(entries):
        memory[group_key] = fresh
        save_tenant(str(tenant.get("uid") or ""), tenant)
    return fresh


def _remember_tool_call(tenant: Dict[str, Any], group_key: str, name: str, args: Dict[str, Any]) -> None:
    memory = tenant.setdefault("toolMemory", {})
    entries = memory.get(group_key) or []
    entries = [e for e in entries if e.get("name") != name]
    entries.insert(0, {"name": name, "args": args or {}, "at": time.time()})
    memory[group_key] = entries[:3]
    save_tenant(str(tenant.get("uid") or ""), tenant)


# ---------------------------------------------------------------------------
# Parallel tool execution.
# ---------------------------------------------------------------------------

def _execute_one_tool(tenant: Dict[str, Any], descriptor: Dict[str, Any],
                      args: Dict[str, Any], group_id: Optional[str],
                      number: Optional[str]) -> Dict[str, Any]:
    name = str(descriptor.get("name") or "")
    if name == "calculate":
        result = calculate(str((args or {}).get("expression") or ""))
        return {"name": name, "args": args, "ok": bool(result.get("ok")),
                "text": result.get("text", ""), "ms": 0}
    if not _source_allowed(tenant, str(descriptor.get("sourceId") or ""), group_id, number):
        return {"name": name, "args": args, "ok": False,
                "text": "Tool not allowed for this group/number.", "ms": 0}
    started = time.time()
    try:
        result = execute_internal_tool(tenant, descriptor, args or {})
    except Exception as exc:
        result = {"ok": False, "text": f"Tool call failed: {str(exc)[:300]}"}
    elapsed_ms = int((time.time() - started) * 1000)
    return {"name": name, "args": args, "ok": bool(result.get("ok", True)),
            "text": str(result.get("text") or ""), "ms": elapsed_ms}


def _execute_tools_parallel(tenant: Dict[str, Any], calls: List[Tuple[Dict[str, Any], Dict[str, Any]]],
                            group_id: Optional[str], number: Optional[str]) -> List[Dict[str, Any]]:
    """Run independent tool calls in parallel, each with a per-call timeout."""
    results: List[Dict[str, Any]] = []
    if not calls:
        return results
    with ThreadPoolExecutor(max_workers=min(len(calls), 8)) as pool:
        future_to_call = {
            pool.submit(_execute_one_tool, tenant, desc, args, group_id, number): (desc, args)
            for desc, args in calls
        }
        for future in as_completed(future_to_call, timeout=TOOL_CALL_TIMEOUT + 5):
            desc, args = future_to_call[future]
            try:
                result = future.result(timeout=TOOL_CALL_TIMEOUT)
            except Exception as exc:
                result = {"name": str(desc.get("name")), "args": args, "ok": False,
                          "text": f"Tool call timed out or failed: {str(exc)[:200]}", "ms": 0}
            results.append(result)
    return results



def call_nvidia(api_key: str, model: str, messages: List[Dict[str, Any]], tools: Optional[List[Dict[str, Any]]] = None,
                stream: bool = False, max_tokens: int = 1024, seed: int = 0,
                reasoning_effort: Optional[str] = None) -> Dict[str, Any]:
    """Call the NVIDIA NIM chat/completions endpoint (OpenAI-compatible).

    Mirrors the NVIDIA sample:
      POST https://integrate.api.nvidia.com/v1/chat/completions
      headers: Authorization: Bearer <key>, Accept: text/event-stream (stream) / application/json
      body: {model, messages, stream, max_tokens, seed, reasoning_effort, ...}
    """
    payload: Dict[str, Any] = {
        "model": model or DEFAULT_MODEL,
        "messages": messages,
        "stream": stream,
        "temperature": 0.2,
        "max_tokens": max_tokens,
        "seed": seed,
        "chat_template_kwargs": {"enable_thinking": False},
    }
    if reasoning_effort:
        payload["reasoning_effort"] = reasoning_effort
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "Accept": "text/event-stream" if stream else "application/json",
    }
    try:
        response = core.requests.post(core.NVIDIA_URL, json=payload, headers=headers, timeout=25,
                                      stream=stream)
    except Exception as exc:
        raise AgentError(f"Could not reach NVIDIA: {str(exc)[:180]}")
    status = int(getattr(response, "status_code", 200) or 200)
    if status >= 400:
        detail = core._response_detail(response)
        raise AgentError(f"NVIDIA API error (HTTP {status}): {detail}")
    if stream:
        chunks: List[str] = []
        for line in response.iter_lines(decode_unicode=True):
            if not line:
                continue
            if line.startswith("data: "):
                data = line[len("data: "):]
                if data.strip() == "[DONE]":
                    continue
                try:
                    chunk = json.loads(data)
                except Exception:
                    continue
                choice = (chunk.get("choices") or [{}])[0]
                delta = choice.get("delta") or {}
                if delta.get("content"):
                    chunks.append(delta["content"])
        return {"content": "".join(chunks), "streamed": True}
    try:
        data = response.json()
    except Exception:
        raise AgentError("NVIDIA returned an invalid response")
    try:
        message = (data.get("choices") or [{}])[0].get("message") or {}
    except Exception:
        raise AgentError("NVIDIA response had no message")
    if not isinstance(message, dict):
        raise AgentError("NVIDIA response message was invalid")
    return message


def _is_yes(text: str) -> bool:
    return bool(re.match(r"^\s*(yes|y|confirm|confirmed|ok yes|yes please)\b", str(text or ""), re.IGNORECASE))


def _normalise_tool_calls(message: Dict[str, Any]) -> List[Dict[str, Any]]:
    calls = message.get("tool_calls")
    if not isinstance(calls, list) or not calls:
        legacy = message.get("function_call")
        if isinstance(legacy, dict) and legacy.get("name"):
            calls = [{"id": f"call_{secrets.token_hex(4)}", "type": "function", "function": legacy}]
        else:
            return []
    out = []
    for index, call in enumerate(calls):
        if not isinstance(call, dict):
            continue
        fn = call.get("function") if isinstance(call.get("function"), dict) else {}
        name = fn.get("name") or call.get("name")
        if not name:
            continue
        args = fn.get("arguments")
        out.append({
            "id": str(call.get("id") or f"call_{index}_{secrets.token_hex(3)}"),
            "name": str(name),
            "raw_arguments": args,
        })
    return out


def _parse_arguments(raw: Any) -> Dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {"value": parsed}
    except Exception:
        return {"_raw": str(raw)[:500]}


def run_agent(
    tenant: Dict[str, Any],
    question: str,
    *,
    user: Optional[Dict[str, Any]] = None,
    sender_name: str = "",
    context_messages: Optional[List[Dict[str, Any]]] = None,
    pending_key: str = "self",
    group_id: Optional[str] = None,
    number: Optional[str] = None,
) -> Dict[str, Any]:
    """Run the bounded model -> tool -> model loop for one question.

    Returns ``{answer, steps, pending?, retrieved:{tools,chunks}}``. Write tools
    are never executed until the asker replies "yes" to a confirmation that names
    the action. Independent tool calls run in parallel; per-call timeout is
    TOOL_CALL_TIMEOUT seconds.
    """
    api_key = _model_api_key(tenant)
    if not api_key:
        raise AgentError("NVIDIA API key is not configured")
    agent_id = str(core.active_agent().get("id") or "")
    model = str((tenant.get("model") or {}).get("model") or DEFAULT_MODEL)
    confirmations = tenant.setdefault("confirmations", {})
    pending = confirmations.get(pending_key)
    steps: List[Dict[str, Any]] = []
    started = time.time()
    confirm_seed: Optional[Dict[str, Any]] = None
    retrieved: Dict[str, Any] = {"tools": [], "chunks": []}

    # --- Retrieve tools (RAG) + knowledge, honouring access control. -------
    group_key = group_id or number or "self"
    descriptors, offered = retrieve_tools(tenant, str(question), context_messages,
                                          group_id=group_id, number=number, agent_id=agent_id)
    retrieved["tools"] = [d["name"] for d in descriptors]
    knowledge_chunks = retrieve_knowledge(tenant, str(question))
    retrieved["chunks"] = [{"title": c["title"], "score": c["score"]} for c in knowledge_chunks]

    now = _dt.datetime.now(_dt.timezone.utc)
    sheet = prompt_layers.date_cheat_sheet(now=now)
    openai_tools, name_map = _bundle_from_descriptors(descriptors)

    if pending and _is_yes(str(question)):
        source = next(
            (d for d in name_map.values()
             if str(d.get("sourceId")) == str(pending.get("sourceId")) and str((d.get("raw") or {}).get("name")) == str(pending.get("rawName"))),
            None,
        )
        if not source:
            confirmations.pop(pending_key, None)
            return {"answer": "That action is no longer available because the tool was disabled or removed.", "steps": []}
        tool_started = time.time()
        result = execute_internal_tool(tenant, source, pending.get("args") or {})
        elapsed_ms = int((time.time() - tool_started) * 1000)
        steps.append({"tool": source["name"], "args": pending.get("args") or {}, "ms": elapsed_ms, "ok": bool(result.get("ok"))})
        tenant.setdefault("stats", {})["toolCalls"] = int(tenant.setdefault("stats", {}).get("toolCalls", 0)) + 1
        confirmations.pop(pending_key, None)
        confirm_seed = {
            "callName": pending.get("callName") or source.get("callName") or source["name"],
            "args": pending.get("args") or {},
            "result": result,
        }
    elif pending:
        confirmations.pop(pending_key, None)

    messages: List[Dict[str, Any]] = [
        {"role": "system", "content": _system_prompt(tenant, user=user, tools=descriptors,
                                                     knowledge_chunks=knowledge_chunks,
                                                     question=str(question), now=now)}
    ]
    chat_turns: List[Dict[str, Any]] = []
    context_lines = []
    for item in context_messages or []:
        role = item.get("role")
        item_text = str(item.get("text") or "").strip()
        if role in ("user", "assistant") and item_text:
            if role == "assistant" and _is_generic_assistant_line(item_text):
                continue
            chat_turns.append({"role": role, "content": item_text})
        else:
            who = item.get("senderName") or item.get("senderId") or "Member"
            context_lines.append(f"{who}: {item.get('text') or ''}")
    messages.extend(chat_turns)
    user_text = str(question)
    if context_lines:
        user_text = "Recent group messages (oldest first):\n" + "\n".join(context_lines) + f"\n\nQuestion from {sender_name or 'member'}: {question}"
    messages.append({"role": "user", "content": user_text})

    if confirm_seed:
        call_id = f"call_confirm_{secrets.token_hex(4)}"
        messages.append({
            "role": "assistant",
            "content": None,
            "tool_calls": [{
                "id": call_id,
                "type": "function",
                "function": {"name": confirm_seed["callName"], "arguments": json.dumps(confirm_seed["args"])},
            }],
        })
        messages.append({
            "role": "tool",
            "tool_call_id": call_id,
            "name": confirm_seed["callName"],
            "content": tool_layer.truncate_result(confirm_seed["result"].get("text") or ""),
        })

    late_notice_sent = False
    for _round in range(MAX_AGENT_ROUNDS):
        if time.time() - started > AGENT_TIME_BUDGET:
            raise AgentError("The assistant ran out of time")
        # One short progress notice if the loop is taking a while.
        if (not late_notice_sent) and (time.time() - started > LATE_NOTICE_THRESHOLD):
            late_notice_sent = True
        message = call_nvidia(api_key, model, messages, openai_tools or None)
        tool_calls = _normalise_tool_calls(message)
        if not tool_calls:
            raw_answer = str(message.get("content") or "").strip()
            answer = _strip_generic_persona_boilerplate(tenant, raw_answer)
            if not answer:
                if raw_answer:
                    # The persona is active but the model only returned a banned
                    # generic introduction. Ask once more with an explicit nudge.
                    retry_messages = list(messages) + [
                        {"role": "assistant", "content": raw_answer},
                        {"role": "system", "content": (
                            "That reply was a forbidden generic assistant introduction. "
                            "Answer the user's latest question again, in first person, "
                            "exactly as the saved Agent persona's rules and examples say."
                        )},
                    ]
                    retry = call_nvidia(api_key, model, retry_messages, openai_tools or None)
                    answer = _strip_generic_persona_boilerplate(
                        tenant, str(retry.get("content") or "").strip()
                    )
                if not answer:
                    answer = "Sorry, could you ask that once more?"
            return {"answer": answer, "steps": steps, "retrieved": retrieved}

        assistant_msg: Dict[str, Any] = {"role": "assistant", "content": message.get("content") or None, "tool_calls": []}
        for call in tool_calls:
            assistant_msg["tool_calls"].append({
                "id": call["id"],
                "type": "function",
                "function": {"name": call["name"], "arguments": json.dumps(_parse_arguments(call["raw_arguments"])) if not isinstance(call["raw_arguments"], str) else call["raw_arguments"]},
            })
        messages.append(assistant_msg)

        calls_to_run: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
        unknown_names: List[str] = []
        for call in tool_calls:
            args = _parse_arguments(call["raw_arguments"])
            call_name = str(call["name"])
            descriptor = name_map.get(call_name)
            if not descriptor:
                # Model asked for a tool we did not offer: offer a wider set once.
                unknown_names.append(call_name)
                messages.append({
                    "role": "tool", "tool_call_id": call["id"], "name": call_name,
                    "content": "That tool is not in the offered set for this workspace.",
                })
                steps.append({"tool": call_name, "args": args, "ms": 0, "ok": False})
                continue
            # Access control: enforce before every tool call.
            if not _source_allowed(tenant, str(descriptor.get("sourceId") or ""), group_id, number):
                messages.append({
                    "role": "tool", "tool_call_id": call["id"], "name": call_name,
                    "content": "This tool is not allowed for this group or number.",
                })
                steps.append({"tool": descriptor["name"], "args": args, "ms": 0, "ok": False})
                continue
            read_only = bool(descriptor.get("readOnly"))
            if not read_only:
                confirm_mode = str((tenant.get("model") or {}).get("confirm") or "ask").lower()
                if confirm_mode == "off":
                    messages.append({
                        "role": "tool", "tool_call_id": call["id"], "name": call_name,
                        "content": "This action changes data and write tools are disabled for this workspace.",
                    })
                    steps.append({"tool": descriptor["name"], "args": args, "ms": 0, "ok": False})
                    continue
                # Ask the human to confirm — naming the exact action.
                confirmations[pending_key] = {
                    "sourceId": descriptor.get("sourceId"),
                    "rawName": str((descriptor.get("raw") or {}).get("name") or descriptor["name"]),
                    "callName": call_name,
                    "args": args,
                    "createdAt": time.time(),
                }
                action_desc = descriptor.get("description") or descriptor["name"]
                confirm_text = (
                    f"This action changes data. To confirm, reply \"yes\": run {descriptor['name']} "
                    f"({action_desc}) with {json.dumps(args, ensure_ascii=False)}."
                )
                return {"answer": confirm_text, "steps": steps, "retrieved": retrieved, "pending": True}
            calls_to_run.append((descriptor, args))

        if calls_to_run:
            results = _execute_tools_parallel(tenant, calls_to_run, group_id, number)
            # Map results back to tool_call_id preserving order of calls_to_run.
            result_by_name_args = {}
            for r in results:
                result_by_name_args[(r["name"], json.dumps(r["args"], sort_keys=True))] = r
            for call in tool_calls:
                call_name = str(call["name"])
                descriptor = name_map.get(call_name)
                if not descriptor or not _source_allowed(tenant, str(descriptor.get("sourceId") or ""), group_id, number):
                    continue
                args = _parse_arguments(call["raw_arguments"])
                r = result_by_name_args.get((descriptor["name"], json.dumps(args, sort_keys=True)))
                if not r:
                    continue
                _remember_tool_call(tenant, group_key, descriptor["name"], args)
                elapsed_ms = int(r.get("ms", 0))
                steps.append({"tool": descriptor["name"], "args": args, "ms": elapsed_ms, "ok": bool(r.get("ok"))})
                tenant.setdefault("stats", {})["toolCalls"] = int(tenant.setdefault("stats", {}).get("toolCalls", 0)) + 1
                messages.append({
                    "role": "tool",
                    "tool_call_id": call["id"],
                    "name": call_name,
                    "content": tool_layer.truncate_result(r.get("text") or ("Tool failed" if not r.get("ok") else "")),
                })

        # If the model asked for an unknown tool, widen the offered set once and
        # continue the loop so it can retry with more tools.
        if unknown_names:
            wider, _wider_offered = retrieve_tools(tenant, str(question), context_messages,
                                                  group_id=group_id, number=number, agent_id=agent_id)
            wider_names = {d["name"] for d in wider}
            new_offered = [d for d in wider if d["name"] not in {d2["name"] for d2 in descriptors}]
            if new_offered:
                openai_tools2, name_map2 = _agent_tool_bundle_from(tenant, group_id, number, force_tools=wider)
                openai_tools = openai_tools2
                name_map = name_map2
                descriptors = wider
                retrieved["tools"] = [d["name"] for d in wider]
                messages.append({
                    "role": "system",
                    "content": "Here is a wider set of tools for this workspace. Retry the request using only these tools.",
                })

    raise AgentError("The assistant used too many tool rounds")


def _bundle_from_descriptors(descriptors: List[Dict[str, Any]]
                            ) -> Tuple[List[Dict[str, Any]], Dict[str, Dict[str, Any]]]:
    """Build OpenAI tools + name map from a descriptor list."""
    counts: Dict[str, int] = {}
    for desc in descriptors:
        counts[desc["name"]] = counts.get(desc["name"], 0) + 1
    openai_tools: List[Dict[str, Any]] = []
    name_map: Dict[str, Dict[str, Any]] = {}
    for desc in descriptors:
        base = _slug(desc["name"], "tool")
        call_name = base
        if counts[desc["name"]] > 1:
            call_name = f"{_slug(desc['sourceName'] or desc['sourceId'])}__{base}"[:64]
        suffix = 2
        while call_name in name_map:
            call_name = f"{base}_{suffix}"[:64]
            suffix += 1
        desc = dict(desc)
        desc["callName"] = call_name
        name_map[call_name] = desc
        openai_tools.append(tool_layer.to_openai_tool(desc, call_name))
    return openai_tools, name_map


def _agent_tool_bundle_from(tenant: Dict[str, Any], group_id: Optional[str],
                            number: Optional[str],
                            force_tools: Optional[List[Dict[str, Any]]] = None
                            ) -> Tuple[List[Dict[str, Any]], Dict[str, Dict[str, Any]]]:
    """Build OpenAI tools + name map from the offered descriptor list."""
    if force_tools is not None:
        return _bundle_from_descriptors(force_tools)
    descriptors, _ = retrieve_tools(tenant, "", [], group_id, number)
    return _bundle_from_descriptors(descriptors)



# ---------------------------------------------------------------------------
# Incoming group webhook (/hook/<tenant>)
# ---------------------------------------------------------------------------

def _digits(value: Any) -> str:
    return re.sub(r"\D", "", str(value or ""))


def _bot_ids(tenant: Dict[str, Any]) -> List[str]:
    wa = tenant.get("whatsapp") or {}
    ids = []
    for raw in (wa.get("botNumber"), wa.get("botJid"), os.environ.get("WA_BOT_NUMBER", "")):
        text = str(raw or "").strip()
        if not text:
            continue
        ids.append(text)
        d = _digits(text)
        if d and d not in ids:
            ids.append(d)
    return ids


def _mentions_bot(tenant: Dict[str, Any], parsed: Dict[str, Any]) -> bool:
    mentions = parsed.get("mentions") or []
    bot_ids = _bot_ids(tenant)
    bot_digits = [_digits(x) for x in bot_ids if _digits(x)]
    if mentions:
        if not bot_digits:
            # If the bot number is not configured, do not trigger on mere
            # payload mentions – the user must set WA_BOT_NUMBER or the
            # tenant's whatsapp.botNumber for mention‑based replies.
            return False
        for mention in mentions:
            md = _digits(mention)
            for bd in bot_digits:
                if bd and (bd == md or bd in md or (md and md in bd)):
                    return True
        return False
    text = str(parsed.get("text") or "")
    for bd in bot_digits:
        if bd and re.search(r"@" + re.escape(bd) + r"\b", text):
            return True
    return False


def _record_payload_preview(tenant: Dict[str, Any], data: Any) -> str:
    preview = _preview(data)
    previews = tenant.setdefault("payloadPreviews", [])
    previews.append({"at": time.time(), "preview": preview})
    tenant["payloadPreviews"] = previews[-5:]
    print("[group-agent] payload preview:", preview[:400])
    return preview


def handle_group_hook(method: str, tenant_ident: str, body: bytes, headers: Optional[Dict[str, str]]) -> Tuple[int, Dict[str, str], bytes]:
    users = _users()
    uid, user = _find_user_any(users, tenant_ident)
    if not uid or not user:
        return _json_response(404, {"ok": False, "error": "tenant not found"})
    tenant = get_tenant(uid)
    if method != "POST":
        return _json_response(405, {"ok": False, "error": "method not allowed"})
    secret = security.decrypt_secret((tenant.get("whatsapp") or {}).get("webhookSecret"))
    if not secret:
        secret = os.environ.get("WA_WEBHOOK_SECRET") or os.environ.get("WAGATE_WEBHOOK_SECRET") or ""
    signature = (
        core._header(headers, "wagate-signature")
        or core._header(headers, "x-wagate-signature")
        or core._header(headers, "x-signature")
    )
    # Security order matters: verify the raw-body signature before parsing or
    # looking at either the group settings or the private-chat allow-list.
    if not core.verify_webhook_signature(body, signature, secret=secret or None):
        return _json_response(401, {"ok": False, "error": "invalid signature"})
    try:
        data = json.loads(body.decode("utf-8") or "{}")
    except Exception:
        return _json_response(400, {"ok": False, "error": "invalid json"})
    if not isinstance(data, dict):
        return _json_response(400, {"ok": False, "error": "invalid payload"})

    event_type = str(data.get("event") or data.get("type") or "")[:80]
    # Detect WaGate device logout events — these mean the session is no longer valid.
    # When this happens we clear the connected flag so the console prompts the user
    # to re‑establish the WaGate connection.
    if event_type.lower().find("logged_out") != -1:
        tenant["whatsapp"]["connected"] = False
        save_tenant(uid, tenant)
        # Also log a clear message so the operator knows why events may stop flowing.
        print("[group-agent] WARNING: WaGate device logged out — session invalidated. "
              "The console will show WaGate as disconnected. Re‑save WhatsApp settings to reconnect.")
    _record_payload_preview(tenant, data)
    parsed = parse_group_message(data)
    group_id = parsed["groupId"]
    is_private = not group_id
    group = _find_group(tenant, group_id) if group_id else None
    private_cfg = tenant.get("privateChat") or {}
    if parsed["fromMe"]:
        if group and group.get("enabled") and parsed["text"]:
            _store_group_message(tenant, parsed)
        save_tenant(uid, tenant)
        return _json_response(200, {"ok": True, "ignored": True, "reason": "own_message"})
    sender = parsed["senderId"]
    if not sender or not parsed["text"]:
        save_tenant(uid, tenant)
        return _json_response(200, {"ok": True, "ignored": True, "reason": "no_sender_or_text"})
    # Ignore the bot's own messages echoed back as incoming events.
    sender_digits = _digits(sender)
    if sender_digits and sender_digits in [_digits(x) for x in _bot_ids(tenant) if _digits(x)]:
        if group and group.get("enabled"):
            _store_group_message(tenant, parsed)
        save_tenant(uid, tenant)
        return _json_response(200, {"ok": True, "ignored": True, "reason": "own_message"})

    # Allow-list gate: private chats always require it; groups only when
    # privateChat.limitGroups is enabled. An empty allow-list means "allow
    # everyone" so a fresh workspace works without adding numbers first.
    # Never applies to /ask or the MCP link.
    allowed_numbers = _allowed_number_set(tenant)
    allow_everyone = not allowed_numbers
    needs_allow_list = is_private or bool(private_cfg.get("limitGroups"))
    identity: Dict[str, Any] = {"phone": "", "lid": "", "source": "", "error": ""}
    if needs_allow_list:
        identity = _resolve_sender_phone(tenant, parsed)
        phone = identity.get("phone") or ""
        if not phone:
            shown = identity.get("lid") or sender
            _log_ignored_not_allowed(
                uid, shown, identity.get("error") or "Sender is not allowed", event_type,
            )
            save_tenant(uid, tenant)
            reason = "private_or_non_group" if (is_private and not private_cfg.get("enabled")) else "not_allowed"
            return _json_response(200, {
                "ok": True, "ignored": True, "reason": reason,
                "error": identity.get("error") or "not allowed",
            })
        if is_private:
            if not private_cfg.get("enabled"):
                _log_ignored_not_allowed(uid, phone, "Private chat is disabled", event_type)
                save_tenant(uid, tenant)
                return _json_response(200, {"ok": True, "ignored": True, "reason": "private_or_non_group"})
            if not allow_everyone and phone not in allowed_numbers:
                _log_ignored_not_allowed(uid, phone, "Number is not on the allowed list", event_type)
                save_tenant(uid, tenant)
                return _json_response(200, {"ok": True, "ignored": True, "reason": "not_allowed"})
        elif not allow_everyone and phone not in allowed_numbers:
            _log_ignored_not_allowed(
                uid, phone, "Sender is not on the allowed list (limitGroups is enabled)", event_type,
            )
            save_tenant(uid, tenant)
            return _json_response(200, {"ok": True, "ignored": True, "reason": "not_allowed"})

    if is_private:
        phone = str(identity.get("phone") or "")
        if not core._claim_incoming(
            uid, parsed["messageId"], phone, parsed["text"],
            include_content=not parsed["messageId"],
        ):
            save_tenant(uid, tenant)
            return _json_response(200, {"ok": True, "duplicate": True})
        pending_key = f"private:{phone}"
        allowed, notice, send_notice = _rate_allows(tenant, phone, f"private:{phone}")
        if not allowed:
            sent = 0
            if send_notice and notice:
                sent = 1 if send_whatsapp(tenant, phone, notice).get("ok") else 0
            save_tenant(uid, tenant)
            return _json_response(200, {
                "ok": True, "ignored": True, "reason": "rate_limited",
                "noticeSent": bool(sent),
            })
        sender_name = parsed.get("senderName") or phone
        try:
            loop_result = run_agent(
                tenant, parsed["text"],
                user=user, sender_name=sender_name,
                context_messages=[], pending_key=pending_key,
                group_id=None, number=phone,
            )
            answer = str(loop_result.get("answer") or "").strip()
            steps = loop_result.get("steps") or []
            retrieved = loop_result.get("retrieved") or {}
        except Exception as exc:
            print("[group-agent] agent loop failed:", str(exc)[:200])
            answer = "Sorry, I could not complete that request right now. Please try again shortly."
            steps = []
            retrieved = {}
        sent_ids: List[str] = []
        send_error = ""
        for chunk in _split_reply(answer):
            result = send_whatsapp(tenant, phone, chunk)
            if result.get("ok"):
                if result.get("messageId"):
                    sent_ids.append(str(result["messageId"]))
                    _remember_sent_id(tenant, str(result["messageId"]))
            else:
                send_error = str(result.get("error") or "send failed")
                break
        activity = tenant.setdefault("activity", [])
        activity.insert(0, {
            "who": sender_name,
            "group": "Direct chat",
            "question": parsed["text"][:500],
            "tools": [str(step.get("tool")) for step in steps],
            "at": time.time(),
        })
        del activity[100:]
        stats = tenant.setdefault("stats", {})
        stats["questions"] = int(stats.get("questions", 0)) + 1
        save_tenant(uid, tenant)
        payload_out = {
            "ok": bool(not send_error),
            "delivered": bool(not send_error),
            "private": True,
            "to": phone,
            "answer": answer,
            "steps": steps,
            "retrieved": retrieved,
            "messageIds": sent_ids,
        }
        if send_error:
            payload_out["error"] = send_error
        return _json_response(200, payload_out)

    if not group or not group.get("enabled"):
        save_tenant(uid, tenant)
        return _json_response(200, {"ok": True, "ignored": True, "reason": "group_not_enabled"})
    if not core._claim_incoming(
        uid, parsed["messageId"], sender, parsed["text"],
        include_content=not parsed["messageId"],
    ):
        save_tenant(uid, tenant)
        return _json_response(200, {"ok": True, "duplicate": True})
    # Keep context for every message in an enabled group (even untriggered).
    _store_group_message(tenant, parsed)
    context = _recent_context(tenant, group_id)
    pending_key = f"group:{group_id}:{sender}"
    pending_yes = bool(tenant.setdefault("confirmations", {}).get(pending_key)) and _is_yes(parsed["text"])
    quoted_trigger = bool(parsed["quotedId"]) and parsed["quotedId"] in set(str(x) for x in tenant.get("sentIds", []))
    mentioned = _mentions_bot(tenant, parsed)
    if not (mentioned or quoted_trigger or pending_yes):
        save_tenant(uid, tenant)
        return _json_response(200, {"ok": True, "ignored": True, "reason": "not_triggered"})

    allowed, notice, send_notice = _rate_allows(tenant, sender, group_id)
    if not allowed:
        sent = 0
        if send_notice and notice:
            result = send_whatsapp(tenant, group_id, notice)
            sent = 1 if result.get("ok") else 0
        save_tenant(uid, tenant)
        return _json_response(200, {"ok": True, "ignored": True, "reason": "rate_limited", "noticeSent": bool(sent)})

    sender_name = parsed.get("senderName") or sender
    try:
        loop_result = run_agent(
            tenant, parsed["text"],
            user=user, sender_name=sender_name,
            context_messages=context, pending_key=pending_key,
            group_id=group_id, number=None,
        )
        answer = str(loop_result.get("answer") or "").strip()
        steps = loop_result.get("steps") or []
        retrieved = loop_result.get("retrieved") or {}
    except Exception as exc:
        print("[group-agent] agent loop failed:", str(exc)[:200])
        answer = "Sorry, I could not complete that request right now. Please try again shortly."
        steps = []
        retrieved = {}

    sent_ids = []
    send_error = ""
    for chunk in _split_reply(answer):
        result = send_whatsapp(tenant, group_id, chunk)
        if result.get("ok"):
            if result.get("messageId"):
                sent_ids.append(str(result["messageId"]))
                _remember_sent_id(tenant, str(result["messageId"]))
        else:
            send_error = str(result.get("error") or "send failed")
            break
    activity = tenant.setdefault("activity", [])
    activity.insert(0, {
        "who": sender_name,
        "group": group.get("name") or group_id,
        "question": parsed["text"][:500],
        "tools": [str(step.get("tool")) for step in steps],
        "at": time.time(),
    })
    del activity[100:]
    stats = tenant.setdefault("stats", {})
    stats["questions"] = int(stats.get("questions", 0)) + 1
    save_tenant(uid, tenant)
    payload_out = {
        "ok": bool(not send_error),
        "delivered": bool(not send_error),
        "groupId": group_id,
        "answer": answer,
        "steps": steps,
        "retrieved": retrieved,
        "messageIds": sent_ids,
    }
    if send_error:
        payload_out["error"] = send_error
    return _json_response(200, payload_out)


# ---------------------------------------------------------------------------
# Tenant API (/api/tenant/*)
# ---------------------------------------------------------------------------

def _public_tool(tool: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": tool.get("id"),
        "type": tool.get("type") or "mcp",
        "name": tool.get("name") or "",
        "url": tool.get("url") or "",
        "command": tool.get("command") or "",
        "enabled": bool(tool.get("enabled")),
        "inLink": bool(tool.get("inLink")),
        "status": tool.get("status") or "untested",
        "toolCount": int(tool.get("toolCount") or 0),
        "transport": tool.get("transport") or ("rest" if tool.get("type") == "rest" else "http"),
        "auth": tool.get("auth") or "none",
        "readOnly": bool(tool.get("readOnly", True)),
        "notes": str(tool.get("notes") or ""),
    }


def _state_payload(uid: str, user: Dict[str, Any], tenant: Dict[str, Any], headers: Optional[Dict[str, str]]) -> Dict[str, Any]:
    base = _base_url(headers)
    wa = tenant.get("whatsapp") or {}
    model_cfg = tenant.get("model") or {}
    oauth = tenant.get("oauth") or {}
    clients = []
    for client in oauth.get("clients") or []:
        if client.get("revokedAt"):
            continue
        clients.append({
            "id": client.get("clientId") or client.get("id"),
            "name": client.get("name") or client.get("clientName") or "MCP app",
            "lastUsed": client.get("lastUsed") or client.get("authorizedAt") or "",
        })
    link_cfg = tenant.get("mcpLink") or {}
    wa_link = link_cfg.get("wa") or {}
    username = _owner_username(uid, user)
    return {
        "brand": user.get("brand") or "DAM WhatsApp Agent",
        "account": {
            "name": user.get("name") or user.get("username") or "there",
            "uid": uid,
            "email": user.get("email") or "",
            "phone": user.get("phone") or "",
        },
        "workspace": user.get("company") or user.get("workspace") or username,
        "plan": user.get("plan") or "free",
        "allowStdio": _allow_stdio(),
        "whatsapp": {
            "connected": bool(wa.get("connected")),
            "wagateUrl": wa.get("wagateUrl") or "",
            "deviceId": wa.get("deviceId") or "",
            "hasToken": security.has_secret(wa.get("wagateToken")),
            "hasWebhookSecret": security.has_secret(wa.get("webhookSecret")),
            "webhookUrl": f"{base}/hook/{uid}",
        },
        "groups": [
            {"id": g.get("id"), "name": g.get("name") or g.get("id"), "enabled": bool(g.get("enabled")),
             "sources": [str(s) for s in (g.get("sources") or [])]}
            for g in tenant.get("groups") or []
        ],
        "privateChat": _public_private_chat(tenant),
        "tools": [_public_tool(t) for t in tenant.get("tools") or []],
        "profile": tenant.get("profile") or {},
        "knowledge": tenant.get("knowledge") or [],
        "knowledgeCount": len(tenant.get("knowledge") or []),
        "model": {
            "hasKey": bool(_model_api_key(tenant)),
            "model": model_cfg.get("model") or DEFAULT_MODEL,
            "prompt": model_cfg.get("prompt") or "",
            "confirm": model_cfg.get("confirm") or "ask",
            "perPerson": int(model_cfg.get("perPerson") or 20),
            "perGroup": int(model_cfg.get("perGroup") or 60),
        },
        "gmail": _gmail_status_payload(tenant, uid),
        "activity": list(tenant.get("activity") or [])[:20],
        "chatHistory": list(tenant.get("chatHistory") or [])[-200:],
        "stats": {
            "questions": int((tenant.get("stats") or {}).get("questions") or 0),
            "toolCalls": int((tenant.get("stats") or {}).get("toolCalls") or 0),
        },
        "mcpLink": {
            "url": f"{base}/{tenant.get("uid", "uid0001")}/mcp",
            "clients": clients,
            "wa": {
                "enabled": bool(wa_link.get("enabled")),
                "direct": bool(wa_link.get("direct")),
                "groups": list(wa_link.get("groups") or []),
            },
        },
    }


def _connect_mcp_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "transport": str(payload.get("transport") or "http").strip().lower(),
        "url": str(payload.get("url") or "").strip(),
        "command": str(payload.get("command") or "").strip(),
        "auth": str(payload.get("auth") or "none").strip().lower(),
        "authValue": str(payload.get("authValue") or ""),
    }


def _gmail_redirect(location: str) -> Tuple[int, Dict[str, str], bytes]:
    return 302, {"Location": location, "Cache-Control": "no-store", "X-Frame-Options": "DENY"}, b""


def _gmail_status_payload(tenant: Dict[str, Any], uid: str) -> Dict[str, Any]:
    cfg = tenant.get("gmail") or {}
    accounts: List[Dict[str, Any]] = []
    if gmail_store is not None:
        try:
            accounts = gmail_store.list_accounts(uid)
        except Exception:
            accounts = []
    default = next((str(a.get("email") or "") for a in accounts if a.get("isDefault")), "")
    postgres = bool(gmail_store is not None and (
        os.environ.get("DATABASE_URL") or os.environ.get("POSTGRES_URL") or os.environ.get("AIVEN_DATABASE_URL")
    ))
    return {
        "enabled": bool(cfg.get("enabled")),
        "agents": [str(a) for a in (cfg.get("agents") or ["recruiter", "freelance"])],
        "accounts": accounts,
        "defaultAccount": default,
        "configured": gmail._is_configured(tenant),
        "storage": "postgres" if postgres else "memory",
    }


def _gmail_start_url(tenant: Dict[str, Any], uid: str, headers: Optional[Dict[str, str]],
                     account_hint: str = "") -> str:
    if not gmail._is_configured(tenant):
        raise RuntimeError(
            "Google OAuth is not configured. Set GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET "
            "in the deployment environment, then redeploy."
        )
    if gmail_store is None:
        raise RuntimeError("Gmail storage is unavailable.")
    redirect_uri = _base_url(headers) + "/api/tenant/google/gmail/callback"
    state, verifier, challenge = gmail.new_authorize_request()
    if not gmail_store.create_state(state, uid, account_hint, redirect_uri, verifier, "/console/gmail"):
        raise RuntimeError("Could not start the Gmail sign-in. Please try again.")
    return gmail.authorization_url(
        state, challenge, redirect_uri, login_hint=account_hint,
    )


def _handle_gmail_callback(query: Dict[str, List[str]]) -> Tuple[int, Dict[str, str], bytes]:
    state = str((query.get("state") or [""])[0]).strip()
    error = str((query.get("error") or [""])[0]).strip()
    if error:
        detail = str((query.get("error_description") or [error])[0])
        return _gmail_redirect("/console/gmail?" + urlencode({
            "status": "error",
            "message": f"Google sign-in was cancelled or failed: {detail}"[:300],
        }))
    if gmail_store is None:
        return _gmail_redirect("/console/gmail?" + urlencode({"status": "error", "message": "Gmail storage is unavailable."}))
    record = gmail_store.pop_state(state)
    if not record:
        return _gmail_redirect("/console/gmail?" + urlencode({
            "status": "error",
            "message": "This sign-in link is invalid or has expired. Please connect Gmail again.",
        }))
    uid = str(record.get("tenantUid") or "")
    tenant = get_tenant(uid)
    code = str((query.get("code") or [""])[0]).strip()
    if not code:
        return _gmail_redirect("/console/gmail?" + urlencode({"status": "error", "message": "Google did not return an authorization code."}))
    try:
        token_data = gmail.exchange_code(code, str(record.get("codeVerifier") or ""), str(record.get("redirectUri") or ""), tenant)
        info = gmail.get_user_info(str(token_data.get("access_token") or ""))
        email = str(info.get("email") or record.get("accountHint") or "").strip()
        subject = str(info.get("sub") or email or "").strip()
        account_key = email or subject or secrets.token_hex(8)
        existing = gmail_store.get_account(uid, account_key, include_tokens=False)
        if not gmail.store_tokens(uid, token_data, email, account_key, existing):
            raise RuntimeError("Could not store the Gmail tokens")
        accounts = gmail_store.list_accounts(uid)
        if not any(str(a.get("isDefault")) for a in accounts):
            gmail_store.set_default(uid, account_key)
        save_tenant(uid, tenant)
        return _gmail_redirect("/console/gmail?" + urlencode({
            "status": "connected",
            "account": email or account_key,
        }))
    except Exception as exc:
        logger = logging.getLogger("dam.gmail")
        logger.warning("Gmail callback failed: %s", str(exc)[:240])
        return _gmail_redirect("/console/gmail?" + urlencode({
            "status": "error",
            "message": f"Could not complete Gmail sign-in: {str(exc)[:300]}",
        }))


def _gmail_apply_settings(tenant: Dict[str, Any], payload: Dict[str, Any]) -> Tuple[int, Dict[str, str], bytes]:
    cfg = tenant.setdefault("gmail", {})
    if "enabled" in payload:
        enabled = bool(payload.get("enabled"))
        if enabled and not gmail._is_configured(tenant):
            return _json_response(400, {"ok": False, "error": "Google OAuth credentials are not configured"})
        accounts = gmail_store.list_accounts(str(tenant.get("uid") or "")) if gmail_store else []
        if enabled and not accounts:
            return _json_response(400, {"ok": False, "error": "Connect a Gmail account before enabling Gmail tools"})
        cfg["enabled"] = enabled
    if "agents" in payload:
        raw_agents = payload.get("agents")
        if isinstance(raw_agents, str):
            raw_agents = [part.strip() for part in raw_agents.split(",") if part.strip()]
        if not isinstance(raw_agents, list):
            return _json_response(400, {"ok": False, "error": "agents must be a list"})
        agents = [str(a).strip().lower() for a in raw_agents if str(a).strip()]
        known = {str(a.get("id")) for a in core.all_agents()} if hasattr(core, "all_agents") else set()
        if known:
            agents = [a for a in agents if a in known] or ["recruiter", "freelance"]
        cfg["agents"] = agents[:20]
    save_tenant(str(tenant.get("uid") or ""), tenant)
    return _json_response(200, {"ok": True, "gmail": _gmail_status_payload(tenant, str(tenant.get("uid") or ""))})


def _handle_tenant_api(method: str, path: str, query: Dict[str, List[str]], body: bytes, headers: Optional[Dict[str, str]]) -> Tuple[int, Dict[str, str], bytes]:
    parts = [p for p in path.split("/") if p]
    # /api/tenant/<action>
    action = parts[2] if len(parts) > 2 else ""
    sub = "/".join(parts[3:]) if len(parts) > 3 else ""
    route_name = f"{action}/{sub}".strip("/")
    if route_name == "tools/oauth/callback" and method == "GET":
        return _handle_upstream_oauth_callback(query)
    if route_name == "google/gmail/callback" and method == "GET":
        return _handle_gmail_callback(query)
    payload: Dict[str, Any] = {}
    if method == "POST":
        ctype = core._header(headers, "content-type") or ""
        if route_name == "knowledge" and "multipart/form-data" in ctype.lower():
            uploaded = _parse_multipart_file(body, headers)
            if uploaded is None:
                return _json_response(400, {"ok": False, "error": "No file found in the upload."})
            filename, mime, fbytes = uploaded
            text, err = core._extract_document_text(filename, fbytes, mime)
            if err:
                return _json_response(400, {"ok": False, "error": err})
            if not text or not text.strip():
                return _json_response(400, {"ok": False, "error": "No text found in the uploaded file."})
            base = os.path.splitext(os.path.basename(filename))[0].strip()
            payload = {
                "title": (base or "Uploaded document")[:200],
                "text": text,
                "source": filename.strip()[:200],
            }
        else:
            parsed = _parse_body(body)
            if parsed is None:
                return _json_response(400, {"error": "invalid json"})
            payload = parsed
    users = _users()
    uid, user = core._auth_user(payload, headers, users)
    if not uid or not user:
        return _json_response(401, {"ok": False, "error": "invalid session"})
    tenant = get_tenant(uid)

    if route_name == "state" and method == "GET":
        if _clean_poisoned_chat_history(tenant):
            save_tenant(uid, tenant)
        return _json_response(200, _state_payload(uid, user, tenant, headers))
    if method != "POST" and not (method == "GET" and route_name in ("knowledge", "profile")):
        return _json_response(405, {"ok": False, "error": "method not allowed"})

    if route_name == "allowed":
        cfg = tenant.setdefault("privateChat", {"enabled": False, "limitGroups": False, "numbers": []})
        cfg.setdefault("enabled", True)
        cfg.setdefault("limitGroups", False)
        numbers = cfg.setdefault("numbers", [])
        action = str(payload.get("action") or "").strip().lower()
        if action not in ("add", "remove"):
            return _json_response(400, {"ok": False, "error": "action must be add or remove"})
        number = _normalise_phone_number(payload.get("number"))
        if not number:
            return _json_response(400, {
                "ok": False,
                "error": "Enter a phone number with country code using 8 to 15 digits",
            })
        if action == "add":
            name = str(payload.get("name") or "").strip()[:120]
            existing = None
            for item in numbers:
                if isinstance(item, dict) and _normalise_phone_number(item.get("number")) == number:
                    existing = item
                    break
                if not isinstance(item, dict) and _normalise_phone_number(item) == number:
                    existing = {"number": number, "name": ""}
                    numbers.remove(item)
                    numbers.append(existing)
                    break
            if existing is None:
                existing = {"number": number, "name": name}
                numbers.append(existing)
            elif name:
                existing["name"] = name
            else:
                existing.setdefault("name", "")
            existing["number"] = number
        else:
            cfg["numbers"] = [
                item for item in numbers
                if _normalise_phone_number(item.get("number") if isinstance(item, dict) else item) != number
            ]
        save_tenant(uid, tenant)
        private_chat = _public_private_chat(tenant)
        return _json_response(200, {
            "ok": True,
            "privateChat": private_chat,
            "numbers": private_chat["numbers"],
        })

    if route_name == "allowed/settings":
        cfg = tenant.setdefault("privateChat", {"enabled": False, "limitGroups": False, "numbers": []})
        if "enabled" in payload:
            cfg["enabled"] = bool(payload.get("enabled"))
        else:
            cfg.setdefault("enabled", True)
        if "limitGroups" in payload:
            cfg["limitGroups"] = bool(payload.get("limitGroups"))
        else:
            cfg.setdefault("limitGroups", False)
        cfg.setdefault("numbers", [])
        save_tenant(uid, tenant)
        private_chat = _public_private_chat(tenant)
        return _json_response(200, {"ok": True, "privateChat": private_chat})

    if route_name == "whatsapp":
        wa = tenant.setdefault("whatsapp", {})
        base = str(payload.get("wagateUrl") or wa.get("wagateUrl") or DEFAULT_WAGATE_URL).strip().rstrip("/")
        device = str(payload.get("deviceId") if "deviceId" in payload else wa.get("deviceId") or "").strip()
        token_override = payload.get("wagateToken")
        token = str(token_override).strip() if isinstance(token_override, str) and token_override.strip() else _whatsapp_token(tenant)
        if not token:
            return _json_response(400, {"ok": False, "error": "WaGate token is required"})
        result = core._wagate_test(base_url=base, token=token, device_id=device or None)
        if not result.get("ok"):
            return _json_response(400, {"ok": False, "error": result.get("error") or "WaGate connection check failed"})
        wa["wagateUrl"] = base
        wa["deviceId"] = str(result.get("deviceId") or device or "")
        wa["connected"] = True
        if isinstance(token_override, str) and token_override.strip():
            wa["wagateToken"] = security.encrypt_secret(token_override.strip())
        secret_override = payload.get("webhookSecret")
        if isinstance(secret_override, str) and secret_override.strip():
            wa["webhookSecret"] = security.encrypt_secret(secret_override.strip()[:500])
        google_override = payload.get("googleClientId")
        if isinstance(google_override, str) and google_override.strip():
            wa["googleClientId"] = google_override.strip()[:200]
        google_secret_override = payload.get("googleSecret")
        if isinstance(google_secret_override, str) and google_secret_override.strip():
            wa["googleClientSecret"] = security.encrypt_secret(google_secret_override.strip()[:200])
        # Try to remember the bot's own number for mention matching.
        for dev in result.get("devices") or []:
            if isinstance(dev, dict) and str(dev.get("id") or "") == wa["deviceId"]:
                phone = dev.get("phone") or dev.get("number") or dev.get("jid") or ""
                if phone:
                    wa["botNumber"] = str(phone)
        save_tenant(uid, tenant)
        return _json_response(200, {"ok": True, "connected": True, "deviceId": wa.get("deviceId")})

    if route_name == "google/oauth":
        # Set Google OAuth credentials for MCP link
        client_id = payload.get("client_id")
        client_secret = payload.get("client_secret")
        if client_id:
            tenant["googleClientId"] = client_id.strip()[:200]
        if client_secret:
            tenant["googleClientSecret"] = security.encrypt_secret(client_secret.strip()[:500])
        save_tenant(uid, tenant)
        return _json_response(200, {"ok": True, "message": "Google OAuth credentials saved"})

    if route_name == "google/gmail/start":
        account_hint = str(payload.get("account") or payload.get("email") or "").strip()
        try:
            auth_url = _gmail_start_url(tenant, uid, headers, account_hint)
        except Exception as exc:
            return _json_response(400, {"ok": False, "error": str(exc)[:400]})
        return _json_response(200, {"ok": True, "authUrl": auth_url})

    if route_name == "google/gmail/accounts":
        return _json_response(200, {"ok": True, "gmail": _gmail_status_payload(tenant, uid)})

    if route_name == "google/gmail/settings":
        return _gmail_apply_settings(tenant, payload)

    if route_name == "google/gmail/default":
        key = str(payload.get("account") or payload.get("accountKey") or payload.get("email") or "").strip()
        if not key:
            return _json_response(400, {"ok": False, "error": "account is required"})
        if gmail_store is None or not gmail_store.set_default(uid, key):
            return _json_response(404, {"ok": False, "error": "Gmail account not found"})
        _invalidate_tool_index(uid)
        return _json_response(200, {"ok": True, "gmail": _gmail_status_payload(tenant, uid)})

    if route_name == "google/gmail/disconnect":
        key = str(payload.get("account") or payload.get("accountKey") or payload.get("email") or "").strip()
        if not key:
            return _json_response(400, {"ok": False, "error": "account is required"})
        if gmail_store is None:
            return _json_response(503, {"ok": False, "error": "Gmail storage is unavailable"})
        record = gmail_store.get_account(uid, key, include_tokens=True)
        if not record:
            return _json_response(404, {"ok": False, "error": "Gmail account not found"})
        refresh = security.decrypt_secret(record.get("refreshToken") or "")
        if refresh:
            gmail.revoke_refresh_token(refresh, tenant)
        gmail_store.delete_account(uid, key)
        _invalidate_tool_index(uid)
        return _json_response(200, {"ok": True, "gmail": _gmail_status_payload(tenant, uid)})
    if route_name == "groups":
        group_id = str(payload.get("id") or "").strip()
        if not group_id:
            return _json_response(400, {"ok": False, "error": "group id is required"})
        group = _find_group(tenant, group_id)
        if not group:
            group = {"id": group_id, "name": group_id, "enabled": False}
            tenant.setdefault("groups", []).append(group)
        group["enabled"] = bool(payload.get("enabled"))
        save_tenant(uid, tenant)
        return _json_response(200, {"ok": True, "group": group})

    if route_name == "groups/refresh":
        wa = tenant.get("whatsapp") or {}
        token = _whatsapp_token(tenant)
        fetched = _fetch_wagate_groups(str(wa.get("wagateUrl") or DEFAULT_WAGATE_URL), token, str(wa.get("deviceId") or ""))
        existing = {str(g.get("id")): g for g in tenant.get("groups") or []}
        if fetched:
            merged = []
            for item in fetched:
                prev = existing.get(item["id"]) or {}
                merged.append({"id": item["id"], "name": item.get("name") or prev.get("name") or item["id"], "enabled": bool(prev.get("enabled"))})
            # Keep manually added groups that the API did not return.
            seen = {g["id"] for g in merged}
            for gid, prev in existing.items():
                if gid not in seen:
                    merged.append(prev)
            tenant["groups"] = merged
        save_tenant(uid, tenant)
        return _json_response(200, {"ok": True, "groups": tenant.get("groups") or []})

    if route_name == "tools":
        name = str(payload.get("name") or "").strip()[:80]
        if not name:
            return _json_response(400, {"error": "Connection name is required"})
        transport = str(payload.get("transport") or "http").strip().lower()
        if transport not in ("http", "sse", "rest", "stdio"):
            return _json_response(400, {"error": "Transport must be http, sse, rest or stdio"})
        tool_type = "rest" if (payload.get("type") == "rest" or transport == "rest") else "mcp"
        if transport == "stdio" and not _allow_stdio():
            return _json_response(400, {
                "error": "Local command (stdio) connections are disabled. "
                         "Enable ALLOW_STDIO on a self-hosted server to use them.",
            })
        auth = str(payload.get("auth") or "none").strip().lower()
        if auth not in ("none", "bearer", "oauth"):
            return _json_response(400, {"error": "Authentication must be none, bearer or oauth"})
        auth_value = str(payload.get("authValue") or "")
        read_only = bool(payload.get("readOnly", True))
        url = str(payload.get("url") or "").strip()
        command = str(payload.get("command") or "").strip()
        endpoints = payload.get("endpoints")
        if tool_type == "rest":
            if not url:
                return _json_response(400, {"error": "API base URL is required"})
            if auth == "oauth" and not auth_value:
                return _json_response(400, {
                    "error": "For REST connections choose bearer token auth or paste an OAuth access token.",
                })
            try:
                security.validate_url(url)
            except security.UnsafeURLError as exc:
                return _json_response(400, {"error": str(exc)})
            if isinstance(endpoints, str):
                try:
                    endpoints = json.loads(endpoints)
                except Exception:
                    return _json_response(400, {"error": "Endpoints is not valid JSON"})
            if not isinstance(endpoints, list) or not endpoints:
                return _json_response(400, {"error": "At least one REST endpoint is required"})
            tools_list = tool_layer.build_rest_tools(url, endpoints, read_only)
            transport = "rest"
        else:
            if transport == "stdio":
                if not command:
                    return _json_response(400, {"error": "Command is required for stdio"})
            else:
                if not url:
                    return _json_response(400, {"error": "Server URL is required"})
                transport = "sse" if transport == "sse" else "http"
            if auth == "oauth" and not auth_value:
                pending_tool = {
                    "type": "mcp",
                    "transport": transport,
                    "name": name,
                    "url": url,
                    "command": command,
                    "auth": "oauth",
                    "readOnly": read_only,
                    "endpoints": None,
                }
                try:
                    auth_url = _start_upstream_oauth(uid, pending_tool, headers)
                except Exception as exc:
                    return _json_response(400, {
                        "error": f"Could not start OAuth sign-in for this MCP server: {str(exc)[:280]}",
                    })
                return _json_response(200, {"ok": True, "requiresAuth": True, "authUrl": auth_url})
            spec = {"transport": transport, "url": url, "command": command, "auth": auth, "authValue": auth_value}
            try:
                tools_list = tool_layer.mcp_list_tools(spec)
            except Exception as exc:
                return _json_response(400, {"error": f"Could not connect to MCP server: {str(exc)[:280]}"})
        tool = {
            "id": f"tool_{secrets.token_hex(5)}",
            "type": tool_type,
            "transport": transport,
            "name": name,
            "url": url,
            "command": command,
            "auth": auth,
            "authValue": security.encrypt_secret(auth_value) if auth_value else "",
            "readOnly": read_only,
            "endpoints": endpoints if tool_type == "rest" else None,
            "tools": tools_list,
            "enabled": True,
            "inLink": True,
            "status": "ok",
            "toolCount": len(tools_list),
            "cacheAt": 0,
            "createdAt": time.time(),
        }
        tenant.setdefault("tools", []).append(tool)
        save_tenant(uid, tenant)
        _invalidate_tool_index(uid)
        return _json_response(200, {"ok": True, "tool": _public_tool(tool)})

    if route_name == "tools/test":
        tool = _find_tool(tenant, str(payload.get("id") or ""))
        if not tool:
            return _json_response(404, {"error": "Connection not found"})
        try:
            if tool.get("type") == "rest":
                tools_list = tool_layer.build_rest_tools(tool.get("url") or "", tool.get("endpoints"), bool(tool.get("readOnly", True)))
            else:
                tools_list = tool_layer.mcp_list_tools(_tool_spec(tool, tenant))
            tool["tools"] = tools_list
            tool["toolCount"] = len(tools_list)
            tool["status"] = "ok"
            tool["cacheAt"] = time.time()
            save_tenant(uid, tenant)
            _invalidate_tool_index(uid)
            return _json_response(200, {"ok": True, "toolCount": len(tools_list), "tools": [t.get("name") for t in tools_list]})
        except Exception as exc:
            tool["status"] = "error"
            tool["toolCount"] = 0
            save_tenant(uid, tenant)
            return _json_response(400, {"error": str(exc)[:300]})

    if route_name == "tools/toggle":
        tool = _find_tool(tenant, str(payload.get("id") or ""))
        if not tool:
            return _json_response(404, {"error": "Connection not found"})
        tool["enabled"] = bool(payload.get("enabled"))
        save_tenant(uid, tenant)
        _invalidate_tool_index(uid)
        return _json_response(200, {"ok": True, "tool": _public_tool(tool)})

    if route_name == "tools/delete":
        tool_id = str(payload.get("id") or "")
        if not _find_tool(tenant, tool_id):
            return _json_response(404, {"error": "Connection not found"})
        tenant["tools"] = [t for t in tenant.get("tools") or [] if t.get("id") != tool_id]
        save_tenant(uid, tenant)
        _invalidate_tool_index(uid)
        return _json_response(200, {"ok": True})

    if route_name == "link/tool":
        tool = _find_tool(tenant, str(payload.get("id") or ""))
        if not tool:
            return _json_response(404, {"error": "Connection not found"})
        tool["inLink"] = bool(payload.get("inLink"))
        save_tenant(uid, tenant)
        _invalidate_tool_index(uid)
        return _json_response(200, {"ok": True, "tool": _public_tool(tool)})

    if route_name == "link/whatsapp":
        link = tenant.setdefault("mcpLink", {})
        wa_link = link.setdefault("wa", {"enabled": False, "direct": False, "groups": [], "perHour": DEFAULT_MCP_SEND_PER_HOUR})
        wa_link["enabled"] = bool(payload.get("enabled"))
        wa_link["direct"] = bool(payload.get("direct"))
        groups = payload.get("groups")
        if isinstance(groups, list):
            wa_link["groups"] = [str(g) for g in groups if g]
        if "perHour" in payload:
            try:
                wa_link["perHour"] = max(1, int(payload.get("perHour")))
            except Exception:
                pass
        if "allowWrites" in payload:
            link["allowWrites"] = bool(payload.get("allowWrites"))
        save_tenant(uid, tenant)
        return _json_response(200, {"ok": True, "wa": wa_link})

    if route_name == "link/revoke":
        client_id = str(payload.get("id") or "")
        oauth = tenant.setdefault("oauth", {"tokens": [], "clients": []})
        now = time.time()
        for token in oauth.get("tokens") or []:
            if str(token.get("clientId")) == client_id:
                token["revoked"] = True
                token["revokedAt"] = now
        for client in oauth.get("clients") or []:
            if str(client.get("clientId") or client.get("id")) == client_id:
                client["revokedAt"] = now
        save_tenant(uid, tenant)
        return _json_response(200, {"ok": True})

    if route_name == "link/test":
        definitions = gateway_tool_definitions(tenant, fetch=True)
        save_tenant(uid, tenant)
        names = [d["name"] for d in definitions]
        return _json_response(200, {"ok": True, "toolCount": len(names), "tools": names})

    if route_name == "model":
        cfg = tenant.setdefault("model", {})
        if "model" in payload:
            cfg["model"] = str(payload.get("model") or DEFAULT_MODEL).strip() or DEFAULT_MODEL
        if "prompt" in payload:
            old_prompt = str(cfg.get("prompt") or "")
            new_prompt = str(payload.get("prompt") or "")[:8000]
            cfg["prompt"] = new_prompt
            if new_prompt != old_prompt:
                # A new persona should start with a clean conversation so old
                # assistant replies cannot bias the model's voice.
                tenant["chatHistory"] = []
        if "confirm" in payload:
            confirm = str(payload.get("confirm") or "ask").strip().lower()
            cfg["confirm"] = confirm if confirm in ("ask", "off") else "ask"
        for field, default in (("perPerson", 20), ("perGroup", 60)):
            if field in payload:
                try:
                    cfg[field] = max(1, int(payload.get(field)))
                except Exception:
                    cfg[field] = default
        api_key = payload.get("apiKey")
        if isinstance(api_key, str) and api_key.strip():
            cfg["apiKey"] = security.encrypt_secret(api_key.strip())
        save_tenant(uid, tenant)
        return _json_response(200, {
            "ok": True,
            "model": {
                "hasKey": bool(_model_api_key(tenant)),
                "model": cfg.get("model") or DEFAULT_MODEL,
                "prompt": cfg.get("prompt") or "",
                "confirm": cfg.get("confirm") or "ask",
                "perPerson": int(cfg.get("perPerson") or 20),
                "perGroup": int(cfg.get("perGroup") or 60),
            },
        })

    if route_name == "tools/notes":
        tool = _find_tool(tenant, str(payload.get("id") or ""))
        if not tool:
            return _json_response(404, {"error": "Connection not found"})
        notes = str(payload.get("notes") or "")[:1000]
        tool["notes"] = notes
        save_tenant(uid, tenant)
        _invalidate_tool_index(uid)
        return _json_response(200, {"ok": True, "tool": _public_tool(tool)})

    if route_name == "access":
        target = str(payload.get("groupId") or payload.get("number") or "").strip()
        sources = payload.get("sources")
        if not target:
            return _json_response(400, {"ok": False, "error": "groupId or number is required"})
        if not isinstance(sources, list):
            return _json_response(400, {"ok": False, "error": "sources must be a list"})
        sources = [str(s) for s in sources if s]
        is_number = str(payload.get("groupId") or "") == "" and str(payload.get("number") or "") != ""
        if is_number:
            target = _normalise_phone_number(payload.get("number")) or target
            cfg = tenant.setdefault("privateChat", {"enabled": False, "limitGroups": False, "numbers": []})
            numbers = cfg.setdefault("numbers", [])
            found = None
            for item in numbers:
                if _normalise_phone_number(item.get("number") if isinstance(item, dict) else item) == target:
                    found = item
                    break
            if found is None:
                found = {"number": target, "name": "", "sources": []}
                numbers.append(found)
            found["sources"] = sources
            save_tenant(uid, tenant)
            return _json_response(200, {"ok": True, "privateChat": _public_private_chat(tenant)})
        group = _find_group(tenant, target)
        if not group:
            group = {"id": target, "name": target, "enabled": False}
            tenant.setdefault("groups", []).append(group)
        group["sources"] = sources
        save_tenant(uid, tenant)
        return _json_response(200, {"ok": True, "group": {"id": group.get("id"), "name": group.get("name") or group.get("id"), "enabled": bool(group.get("enabled")), "sources": sources}})

    if route_name == "profile" and method == "GET":
        profile = tenant.get("profile") or {}
        return _json_response(200, {"ok": True, "profile": profile})

    if route_name == "profile" and method == "POST":
        profile = tenant.setdefault("profile", {})
        for field in ("companyName", "industry", "website", "description", "whatDoes", "timezone", "currency", "locale", "tone"):
            if field in payload:
                profile[field] = str(payload.get(field) or "")[:2000]
        if "glossary" in payload and isinstance(payload.get("glossary"), list):
            clean = []
            for item in payload["glossary"]:
                if isinstance(item, dict) and str(item.get("term") or "").strip() and str(item.get("meaning") or "").strip():
                    clean.append({"term": str(item["term"]).strip()[:120], "meaning": str(item["meaning"]).strip()[:1000]})
            profile["glossary"] = clean[:200]
        if "defaults" in payload and isinstance(payload.get("defaults"), dict):
            profile["defaults"] = {str(k)[:120]: str(v)[:500] for k, v in payload["defaults"].items() if v}
        save_tenant(uid, tenant)
        if "companyName" in payload and str(payload.get("companyName") or "").strip():
            user["company"] = str(payload.get("companyName") or "").strip()[:160]
            core._save_users(users)
        return _json_response(200, {"ok": True, "profile": profile})

    if route_name == "account" and method == "POST":
        profile = tenant.setdefault("profile", {})
        for field in ("name", "email", "phone"):
            if field in payload:
                value = str(payload.get(field) or "").strip()
                profile[field] = value[:2000]
                if field == "email":
                    value = value.lower()
                user[field] = value[:2000]
        save_tenant(uid, tenant)
        core._save_users(users)
        return _json_response(200, {
            "ok": True,
            "profile": profile,
            "account": {
                "name": user.get("name") or user.get("username") or "",
                "email": user.get("email") or "",
                "phone": user.get("phone") or "",
                "uid": uid,
            },
        })

    if route_name == "knowledge" and method == "GET":
        knowledge = tenant.get("knowledge") or []
        public = [{
            "id": c.get("id"),
            "title": c.get("title", ""),
            "source": c.get("source", ""),
            "chunkNo": c.get("chunkNo", 0),
            "textPreview": str(c.get("text") or "")[:200],
        } for c in knowledge]
        return _json_response(200, {"ok": True, "knowledge": public, "count": len(public)})

    if route_name == "knowledge" and method == "POST":
        title = str(payload.get("title") or "").strip()[:200]
        text = str(payload.get("text") or "").strip()
        if not title or not text:
            return _json_response(400, {"ok": False, "error": "title and text are required"})
        source = str(payload.get("source") or "pasted").strip()[:200]
        chunks = _chunk_text(title, text, source)
        tenant.setdefault("knowledge", []).extend(chunks)
        tenant["knowledge"] = tenant["knowledge"][:200]
        save_tenant(uid, tenant)
        _invalidate_tool_index(uid)
        return _json_response(200, {"ok": True, "added": len(chunks), "total": len(tenant.get("knowledge") or [])})

    if route_name == "knowledge/restore":
        incoming = payload.get("chunks")
        if not isinstance(incoming, list):
            return _json_response(400, {"ok": False, "error": "chunks must be a list"})
        existing = tenant.get("knowledge") or []
        if existing:
            return _json_response(200, {"ok": True, "restored": 0, "total": len(existing)})
        cleaned = []
        for index, item in enumerate(incoming[:200]):
            if not isinstance(item, dict):
                continue
            text_value = str(item.get("text") or "").strip()
            if not text_value:
                continue
            title = str(item.get("title") or "Uploaded document").strip()[:200]
            cleaned.append({
                "id": str(item.get("id") or f"k{secrets.token_hex(6)}"),
                "title": title,
                "text": text_value[:12000],
                "source": str(item.get("source") or "restored").strip()[:200],
                "chunkNo": int(item.get("chunkNo") or index),
            })
        tenant["knowledge"] = cleaned[:200]
        save_tenant(uid, tenant)
        return _json_response(200, {"ok": True, "restored": len(tenant["knowledge"]), "total": len(tenant["knowledge"])})

    if route_name == "knowledge/delete":
        kid = str(payload.get("id") or "")
        if not kid:
            return _json_response(400, {"ok": False, "error": "id is required"})
        before = len(tenant.get("knowledge") or [])
        tenant["knowledge"] = [c for c in tenant.get("knowledge") or [] if str(c.get("id")) != kid]
        save_tenant(uid, tenant)
        _invalidate_tool_index(uid)
        return _json_response(200, {"ok": True, "deleted": before - len(tenant.get("knowledge") or [])})

    if route_name == "knowledge/search":
        query = str(payload.get("query") or "").strip()
        if not query:
            return _json_response(400, {"ok": False, "error": "query is required"})
        chunks = retrieve_knowledge(tenant, query)
        return _json_response(200, {"ok": True, "chunks": chunks})

    if route_name == "chat/clear":
        tenant["chatHistory"] = []
        save_tenant(uid, tenant)
        return _json_response(200, {"ok": True, "chatHistory": []})

    if route_name == "tenant/reset":
        # Reset tenant state to defaults, clearing all stored settings
        # This reads from DATABASE_URL if available, ensuring the fix works
        reset_tenant_memory()
        # Clear database state
        core._db_save_state(_tenant_key(uid), default_tenant(uid))
        # Reload tenant with defaults
        state = default_tenant(uid)
        save_tenant(uid, state)
        return _json_response(200, {"ok": True, "reset": True, "message": "Tenant state reset to defaults. Re-enter WaGate credentials in Settings → WhatsApp."})

    if route_name == "ask":
        text = str(payload.get("text") or "").strip()
        if not text:
            return _json_response(400, {"ok": False, "error": "text is required"})
        allowed, notice, _ = _rate_allows(tenant, uid, "__ask__")
        if not allowed:
            notice_text = notice or "Hourly question limit reached. Please try again later."
            history = tenant.setdefault("chatHistory", [])
            if not isinstance(history, list):
                history = tenant["chatHistory"] = []
            history.append({"role": "user", "text": text, "at": time.time()})
            history.append({"role": "assistant", "text": notice_text, "steps": [], "retrieved": {}, "at": time.time()})
            del history[:-200]
            save_tenant(uid, tenant)
            return _json_response(200, {"answer": notice_text, "steps": []})
        history = tenant.setdefault("chatHistory", [])
        if not isinstance(history, list):
            history = tenant["chatHistory"] = []
        prior_context = []
        for item in history[-12:]:
            if not isinstance(item, dict):
                continue
            prior_text = str(item.get("text") or "").strip()
            if not prior_text:
                continue
            prior_role = "assistant" if item.get("role") == "assistant" else "user"
            if prior_role == "assistant" and _is_generic_assistant_line(prior_text):
                continue
            prior_context.append({"role": prior_role, "text": prior_text})
        user_entry = {"role": "user", "text": text, "at": time.time()}
        history.append(user_entry)
        try:
            result = run_agent(
                tenant, text, user=user,
                sender_name=user.get("name") or user.get("username") or "owner",
                context_messages=prior_context, pending_key=f"ask:{uid}",
                group_id=None, number=None,
            )
        except AgentError as exc:
            history.pop()
            save_tenant(uid, tenant)
            return _json_response(400, {"ok": False, "error": str(exc)})
        except Exception as exc:
            history.pop()
            save_tenant(uid, tenant)
            return _json_response(500, {"ok": False, "error": str(exc)[:200]})
        history.append({
            "role": "assistant",
            "text": str(result.get("answer") or ""),
            "steps": result.get("steps") or [],
            "retrieved": result.get("retrieved") or {},
            "at": time.time(),
        })
        del history[:-200]
        activity = tenant.setdefault("activity", [])
        activity.insert(0, {
            "who": user.get("name") or user.get("username") or "Owner",
            "group": "Chat",
            "question": text[:500],
            "tools": [str(s.get("tool")) for s in result.get("steps") or []],
            "at": time.time(),
        })
        del activity[100:]
        tenant.setdefault("stats", {})["questions"] = int(tenant.setdefault("stats", {}).get("questions", 0)) + 1
        save_tenant(uid, tenant)
        return _json_response(200, result)

    return _json_response(404, {"ok": False, "error": "unknown action"})


# ---------------------------------------------------------------------------
# MCP gateway tools (prefixed source__tool + WhatsApp built-ins)
# ---------------------------------------------------------------------------

def gateway_tool_definitions(tenant: Dict[str, Any], fetch: bool = True) -> List[Dict[str, Any]]:
    link_cfg = tenant.get("mcpLink") or {}
    allow_writes = bool(link_cfg.get("allowWrites"))
    definitions: List[Dict[str, Any]] = []
    used_slugs: Dict[str, int] = {}
    now = time.time()
    for conn in tenant.get("tools") or []:
        if not conn.get("enabled") or not conn.get("inLink"):
            continue
        kind = str(conn.get("type") or "mcp")
        raw_tools = list(conn.get("tools") or [])
        if kind != "rest" and fetch:
            cache_at = float(conn.get("cacheAt") or 0)
            if not raw_tools or now - cache_at > MCP_CACHE_SECONDS:
                try:
                    raw_tools = tool_layer.mcp_list_tools(_tool_spec(conn, tenant))
                    conn["tools"] = raw_tools
                    conn["toolCount"] = len(raw_tools)
                    conn["status"] = "ok"
                    conn["cacheAt"] = now
                except Exception:
                    # Keep serving the cached list if one exists.
                    raw_tools = list(conn.get("tools") or [])
        elif kind != "rest":
            raw_tools = raw_tools or []
        base_slug = _slug(conn.get("name") or "source", "source")
        count = used_slugs.get(base_slug, 0) + 1
        used_slugs[base_slug] = count
        slug = base_slug if count == 1 else f"{base_slug}_{count}"
        for raw in raw_tools:
            if not isinstance(raw, dict) or not raw.get("name"):
                continue
            if kind == "rest":
                read_only = str((raw.get("meta") or {}).get("method") or "GET").upper() == "GET"
            else:
                read_only = bool(conn.get("readOnly")) or bool(raw.get("readOnlyHint"))
            if not read_only and not allow_writes:
                continue
            schema = raw.get("inputSchema") or {"type": "object", "properties": {}}
            if not isinstance(schema, dict):
                schema = {"type": "object", "properties": {}}
            definitions.append({
                "name": f"{slug}__{raw.get('name')}",
                "description": str(raw.get("description") or "")[:1024],
                "inputSchema": schema,
                "readOnly": read_only,
                "sourceId": conn.get("id"),
                "sourceName": conn.get("name") or "",
                "rawName": str(raw.get("name")),
                "kind": kind,
                "slug": slug,
                "builtin": "",
            })
    wa_link = link_cfg.get("wa") or {}
    if wa_link.get("enabled"):
        definitions.append({
            "name": "whatsapp_list_groups",
            "description": "List the WhatsApp groups available to this workspace.",
            "inputSchema": {"type": "object", "properties": {}},
            "readOnly": True,
            "sourceId": "whatsapp",
            "sourceName": "WhatsApp",
            "rawName": "whatsapp_list_groups",
            "kind": "builtin",
            "slug": "whatsapp",
            "builtin": "whatsapp_list_groups",
        })
        definitions.append({
            "name": "whatsapp_send_message",
            "description": "Send a WhatsApp message. group_id must be an allowed group; private numbers only if the owner enabled direct messages. Text is capped at 1000 characters.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "group_id": {"type": "string", "description": "Allowed group id (or private number if direct is enabled)"},
                    "text": {"type": "string", "description": "Message text, up to 1000 characters"},
                },
                "required": ["group_id", "text"],
            },
            "readOnly": False,
            "sourceId": "whatsapp",
            "sourceName": "WhatsApp",
            "rawName": "whatsapp_send_message",
            "kind": "builtin",
            "slug": "whatsapp",
            "builtin": "whatsapp_send_message",
        })
    if (tenant.get("gmail") or {}).get("enabled"):
        definitions.extend(gmail.gmail_definitions_for_tenant(tenant, allow_writes=allow_writes))
    return definitions


def _audit(tenant: Dict[str, Any], *, who: str, client_id: str, client_name: str, where: str,
           tool: str, ok: bool, ip: str = "", detail: str = "") -> None:
    entries = tenant.setdefault("audit", [])
    entries.insert(0, {
        "at": time.time(),
        "when": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "who": who,
        "clientId": client_id,
        "clientName": client_name,
        "where": where,
        "tool": tool,
        "ok": bool(ok),
        "ip": ip,
        "detail": detail[:300],
    })
    del entries[500:]


def _wa_send_rate_ok(tenant: Dict[str, Any]) -> bool:
    wa_link = (tenant.get("mcpLink") or {}).get("wa") or {}
    try:
        limit = max(1, int(wa_link.get("perHour") or DEFAULT_MCP_SEND_PER_HOUR))
    except Exception:
        limit = DEFAULT_MCP_SEND_PER_HOUR
    now = time.time()
    cutoff = now - 3600
    sends = [float(t) for t in tenant.get("mcpSendTimes", []) if float(t) > cutoff]
    if len(sends) >= limit:
        tenant["mcpSendTimes"] = sends
        return False
    sends.append(now)
    tenant["mcpSendTimes"] = sends
    return True


def execute_gateway_tool(tenant: Dict[str, Any], definition: Dict[str, Any], args: Dict[str, Any],
                         *, token_meta: Dict[str, Any], ip: str = "") -> Dict[str, Any]:
    args = args if isinstance(args, dict) else {}
    kind = definition.get("kind")
    who = str(token_meta.get("uid") or tenant.get("uid") or "")
    client_id = str(token_meta.get("clientId") or "")
    client_name = str(token_meta.get("clientName") or "")
    if kind == "gmail":
        result = gmail.execute_gmail_tool(
            tenant, str(definition.get("rawName") or definition.get("name") or ""), args,
        )
        _audit(tenant, who=who, client_id=client_id, client_name=client_name,
               where="gmail", tool=str(definition.get("rawName") or definition.get("name")),
               ok=bool(result.get("ok")), ip=ip)
        return result
    if kind == "builtin":
        builtin = definition.get("builtin")
        if builtin == "whatsapp_list_groups":
            groups = [{"id": g.get("id"), "name": g.get("name"), "enabled": bool(g.get("enabled"))}
                      for g in tenant.get("groups") or []]
            text = json.dumps({"groups": groups}, ensure_ascii=False)
            _audit(tenant, who=who, client_id=client_id, client_name=client_name,
                   where="whatsapp", tool=builtin, ok=True, ip=ip)
            return {"ok": True, "text": text}
        if builtin == "whatsapp_send_message":
            target = str(args.get("group_id") or args.get("to") or "").strip()
            text = str(args.get("text") or "").strip()[:MCP_SEND_TEXT_LIMIT]
            if not target or not text:
                _audit(tenant, who=who, client_id=client_id, client_name=client_name,
                       where=target or "whatsapp", tool=builtin, ok=False, ip=ip, detail="missing group_id or text")
                return {"ok": False, "text": "group_id and text are required"}
            wa_link = (tenant.get("mcpLink") or {}).get("wa") or {}
            allowed_groups = [str(g) for g in wa_link.get("groups") or []]
            is_group = _is_group_jid(target)
            if target not in allowed_groups:
                if is_group or not bool(wa_link.get("direct")):
                    _audit(tenant, who=who, client_id=client_id, client_name=client_name,
                           where=target, tool=builtin, ok=False, ip=ip, detail="target not allowed")
                    return {"ok": False, "text": f"Sending to {target} is not allowed by this workspace's MCP link settings."}
            if not _wa_send_rate_ok(tenant):
                _audit(tenant, who=who, client_id=client_id, client_name=client_name,
                       where=target, tool=builtin, ok=False, ip=ip, detail="hourly rate limit")
                return {"ok": False, "text": "Hourly WhatsApp send limit reached. Try again later."}
            group = _find_group(tenant, target)
            where_label = group.get("name") if group else target
            result = send_whatsapp(tenant, target, text)
            if not result.get("ok"):
                _audit(tenant, who=who, client_id=client_id, client_name=client_name,
                       where=str(where_label), tool=builtin, ok=False, ip=ip, detail=result.get("error") or "")
                return {"ok": False, "text": f"Could not send to {where_label}: {result.get('error') or 'send failed'}"}
            msg_id = result.get("messageId") or ""
            _audit(tenant, who=who, client_id=client_id, client_name=client_name,
                   where=str(where_label), tool=builtin, ok=True, ip=ip,
                   detail=f"sent {len(text)} chars" + (f" id={msg_id}" if msg_id else ""))
            return {"ok": True, "text": f"Sent message to {where_label} ({target}): {text}" + (f" [id {msg_id}]" if msg_id else "")}
    # Upstream MCP / REST tool.
    conn = _find_tool(tenant, str(definition.get("sourceId") or ""))
    if not conn or not conn.get("enabled") or not conn.get("inLink"):
        return {"ok": False, "text": "That tool source is disabled or no longer in your MCP link."}
    raw = next((t for t in conn.get("tools") or [] if str(t.get("name")) == str(definition.get("rawName"))), None)
    if raw is None:
        return {"ok": False, "text": "That tool no longer exists on the upstream server."}
    if not bool(definition.get("readOnly")) and not bool((tenant.get("mcpLink") or {}).get("allowWrites")):
        return {"ok": False, "text": "Write tools are off by default for this MCP link."}
    descriptor = {
        "sourceId": conn.get("id"),
        "name": definition.get("rawName"),
        "raw": raw if conn.get("type") != "rest" else {
            "name": raw.get("name"), "description": raw.get("description"), "inputSchema": raw.get("inputSchema"),
            "meta": {**(raw.get("meta") or {}), "baseUrl": str(conn.get("url") or "").rstrip("/")},
        },
    }
    result = execute_internal_tool(tenant, descriptor, args)
    _audit(tenant, who=who, client_id=client_id, client_name=client_name,
           where=str(conn.get("name") or ""), tool=str(definition.get("name")), ok=bool(result.get("ok")), ip=ip)
    return result


# ---------------------------------------------------------------------------
# OAuth 2.1 state helpers (dynamic clients, PKCE, hashed tokens)
# ---------------------------------------------------------------------------

def _oauth_global() -> Dict[str, Any]:
    state = _OAUTH_GLOBAL_MEMORY.get("state")
    if state is None:
        loaded = core._db_load_state("oauth_global")
        state = loaded if isinstance(loaded, dict) else {}
    state.setdefault("clients", [])
    state.setdefault("codes", [])
    state.setdefault("refresh", {})
    _OAUTH_GLOBAL_MEMORY["state"] = state
    return state


def _save_oauth_global() -> None:
    state = _oauth_global()
    core._db_save_state("oauth_global", state)


def _hash_secret(value: str) -> str:
    return hashlib.sha256(str(value or "").encode("utf-8")).hexdigest()


def _pkce_challenge(verifier: str) -> str:
    digest = hashlib.sha256(str(verifier).encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def _valid_redirect_uri(uri: str) -> bool:
    try:
        parsed = urlparse(str(uri or ""))
    except Exception:
        return False
    if not parsed.scheme or not parsed.hostname:
        return False
    if parsed.fragment or parsed.username or parsed.password:
        return False
    if parsed.scheme == "https":
        return True
    if parsed.scheme == "http" and parsed.hostname in ("localhost", "127.0.0.1", "::1"):
        return True
    return False


def _find_oauth_client(client_id: str) -> Optional[Dict[str, Any]]:
    for client in _oauth_global().get("clients") or []:
        if str(client.get("client_id")) == str(client_id):
            return client
    return None


def _remember_tenant_client(tenant: Dict[str, Any], client: Dict[str, Any], *, authorized: bool = True) -> None:
    oauth = tenant.setdefault("oauth", {"tokens": [], "clients": []})
    clients = oauth.setdefault("clients", [])
    entry = next((c for c in clients if str(c.get("clientId")) == str(client.get("client_id"))), None)
    if entry is None:
        entry = {
            "clientId": client.get("client_id"),
            "name": client.get("client_name") or "MCP app",
            "authorizedAt": "",
            "lastUsed": "",
            "revokedAt": 0,
        }
        clients.append(entry)
    entry["name"] = client.get("client_name") or entry.get("name") or "MCP app"
    if authorized:
        entry["revokedAt"] = 0
        if not entry.get("authorizedAt"):
            entry["authorizedAt"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _issue_tokens(tenant: Dict[str, Any], uid: str, client: Dict[str, Any], scope: str = "mcp") -> Dict[str, Any]:
    now = time.time()
    access = secrets.token_urlsafe(32)
    refresh = secrets.token_urlsafe(40)
    access_hash = _hash_secret(access)
    refresh_hash = _hash_secret(refresh)
    oauth = tenant.setdefault("oauth", {"tokens": [], "clients": []})
    oauth.setdefault("tokens", []).append({
        "accessHash": access_hash,
        "refreshHash": refresh_hash,
        "clientId": client.get("client_id"),
        "clientName": client.get("client_name") or "MCP app",
        "uid": uid,
        "scope": scope,
        "createdAt": now,
        "expiresAt": now + 3600,
        "refreshExpiresAt": now + 30 * 86400,
        "revoked": False,
        "lastUsed": 0,
    })
    _remember_tenant_client(tenant, client, authorized=True)
    _oauth_global().setdefault("refresh", {})[refresh_hash] = uid
    _oauth_global().setdefault("access", {})[access_hash] = uid
    _save_oauth_global()
    return {
        "access_token": access,
        "token_type": "Bearer",
        "expires_in": 3600,
        "refresh_token": refresh,
        "scope": scope,
    }


def _oauth_metadata(base: str) -> Dict[str, Any]:
    return {
        "issuer": base,
        "authorization_endpoint": f"{base}/oauth/authorize",
        "token_endpoint": f"{base}/oauth/token",
        "registration_endpoint": f"{base}/oauth/register",
        "revocation_endpoint": f"{base}/oauth/revoke",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none", "client_secret_post", "client_secret_basic"],
        "revocation_endpoint_auth_methods_supported": ["none", "client_secret_post", "client_secret_basic"],
        "scopes_supported": ["mcp"],
    }


def _basic_client_credentials(headers: Optional[Dict[str, str]]) -> Tuple[str, str]:
    raw = core._header(headers or {}, "authorization")
    if not raw.lower().startswith("basic "):
        return "", ""
    try:
        decoded = base64.b64decode(raw.split(" ", 1)[1].strip()).decode("utf-8", errors="replace")
        user, sep, password = decoded.partition(":")
        if not sep:
            return "", ""
        return unquote(user), unquote(password)
    except Exception:
        return "", ""


def _oauth_form_params(body: bytes, headers: Optional[Dict[str, str]]) -> Dict[str, str]:
    content_type = core._header(headers, "content-type").lower()
    raw = body.decode("utf-8", errors="replace") if body else ""
    if "application/json" in content_type or raw.strip().startswith("{"):
        try:
            data = json.loads(raw or "{}")
            return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}
        except Exception:
            return {}
    parsed = parse_qs(raw, keep_blank_values=True)
    return {k: (v[0] if v else "") for k, v in parsed.items()}


def _consent_html(req: Dict[str, Any], error: str = "") -> str:
    client_name = req.get("clientName") or "ChatGPT"
    title = f"{client_name} wants to use your GroupAgent tools"
    safe_title = html.escape(title)
    username = html.escape(str(req.get("username") or ""))
    redirect = html.escape(str(req.get("redirectUri") or ""))
    error_html = f'<p class="err">{html.escape(error)}</p>' if error else ""
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{safe_title}</title>
<style>
body{{font:15px/1.5 system-ui,Segoe UI,sans-serif;background:#f6f9fb;color:#0f172a;margin:0;display:grid;place-items:center;min-height:100vh}}
.card{{background:#fff;border:1px solid #e4eaf0;border-radius:22px;padding:32px;max-width:440px;box-shadow:0 10px 30px -14px rgba(15,60,50,.25)}}
h1{{font-size:22px;margin:0 0 10px}}p{{color:#475569}}code{{background:#f1f5f9;padding:2px 6px;border-radius:6px;font-size:12px;word-break:break-all}}
button{{margin-top:16px;width:100%;border:0;border-radius:99px;padding:12px 18px;font-weight:700;font-size:15px;background:#0f9d73;color:#fff;cursor:pointer}}
.err{{color:#c2410c}}small{{display:block;margin-top:14px;color:#64748b}}
</style></head><body><main class="card">
<h1>{safe_title}</h1>
<p><b>{html.escape(client_name)}</b> is asking to connect to the GroupAgent MCP link for <code>{username}</code>.</p>
<p>It will be able to list and call the tools you switched on for <code>{username}/mcp</code>. You can disconnect it at any time from “My MCP link”.</p>
<p>Redirect: <code>{redirect}</code></p>
{error_html}
<button id="approve" type="button">Approve connection</button>
<small>Only the owner of <b>{username}</b> can approve this request.</small>
</main>
<script>
const req={{request_id:{json.dumps(str(req.get("requestId") or ""))}}};
document.getElementById('approve').onclick=async()=>{{
  let session=null;try{{session=JSON.parse(localStorage.getItem('wa-auth-v2')||'null')}}catch(e){{}}
  if(!session||!session.uid||!session.token){{
    document.querySelector('.card').insertAdjacentHTML('beforeend','<p class="err">Sign in to this GroupAgent account first, then open this link again.</p>');
    return;
  }}
  const res=await fetch('/oauth/approve',{{method:'POST',headers:{{'Content-Type':'application/json','X-User-Id':session.uid,'X-Session-Token':session.token}},body:JSON.stringify({{request_id:req.request_id,uid:session.uid,token:session.token,user:session}})}});
  const data=await res.json().catch(()=>({{}}));
  if(data.redirect_to){{location.href=data.redirect_to;}}
  else{{document.querySelector('.card').insertAdjacentHTML('beforeend','<p class="err">'+String(data.error||'Could not approve')+'</p>');}}
}};
</script>
</body></html>"""


def _handle_oauth(method: str, path: str, query: Dict[str, List[str]], body: bytes,
                  headers: Optional[Dict[str, str]]) -> Tuple[int, Dict[str, str], bytes]:
    base = _base_url(headers)
    segment = path.strip("/").split("/")[-1] if path.strip("/") else ""

    if segment == "register":
        if method != "POST":
            return _json_response(405, {"error": "method_not_allowed"})
        data = _parse_body(body)
        if data is None:
            data = _oauth_form_params(body, headers)
        name = str(data.get("client_name") or "MCP app").strip()[:100]
        redirect_uris = data.get("redirect_uris")
        if isinstance(redirect_uris, str):
            try:
                redirect_uris = json.loads(redirect_uris)
            except Exception:
                redirect_uris = [redirect_uris]
        if not isinstance(redirect_uris, list) or not redirect_uris:
            return _json_response(400, {"error": "invalid_redirect_uri", "error_description": "redirect_uris is required"})
        clean_uris: List[str] = []
        for uri in redirect_uris:
            if not _valid_redirect_uri(str(uri)):
                return _json_response(400, {"error": "invalid_redirect_uri", "error_description": "Redirect URIs must be https (localhost http is allowed for development)"})
            if str(uri) not in clean_uris:
                clean_uris.append(str(uri))
        if not clean_uris:
            return _json_response(400, {"error": "invalid_redirect_uri", "error_description": "No valid redirect URIs"})
        scope = data.get("scope")
        if scope is None:
            scope = "mcp"
        if not isinstance(scope, str):
            return _json_response(400, {"error": "invalid_scope", "error_description": "scope must be a space-separated string"})
        scope = " ".join(str(scope).split())
        if any(part and part != "mcp" for part in scope.split()):
            return _json_response(400, {"error": "invalid_scope", "error_description": "This authorization server only supports the mcp scope"})
        grant_types = data.get("grant_types") or ["authorization_code", "refresh_token"]
        if not isinstance(grant_types, list) or not grant_types:
            return _json_response(400, {"error": "invalid_client_metadata", "error_description": "grant_types is required"})
        grant_types = [str(g) for g in grant_types]
        if not set(grant_types) <= {"authorization_code", "refresh_token"} or "authorization_code" not in grant_types:
            return _json_response(400, {"error": "invalid_client_metadata", "error_description": "Unsupported grant_types"})
        response_types = data.get("response_types") or ["code"]
        if not isinstance(response_types, list) or response_types != ["code"]:
            return _json_response(400, {"error": "unsupported_response_type", "error_description": "Only response_type=code is supported"})
        auth_method = str(data.get("token_endpoint_auth_method") or "none").strip()
        if auth_method not in ("none", "client_secret_post", "client_secret_basic"):
            return _json_response(400, {"error": "invalid_client_metadata", "error_description": "Unsupported token_endpoint_auth_method"})
        client_id = f"client_{secrets.token_hex(12)}"
        client_secret = secrets.token_urlsafe(32) if auth_method != "none" else ""
        client = {
            "client_id": client_id,
            "client_secret_hash": _hash_secret(client_secret) if client_secret else "",
            "client_name": name,
            "redirect_uris": clean_uris,
            "token_endpoint_auth_method": auth_method,
            "grant_types": grant_types,
            "response_types": response_types,
            "scope": scope,
            "created_at": time.time(),
        }
        _oauth_global()["clients"].append(client)
        _save_oauth_global()
        out = {
            "client_id": client_id,
            "client_name": name,
            "redirect_uris": clean_uris,
            "token_endpoint_auth_method": auth_method,
            "grant_types": grant_types,
            "response_types": response_types,
            "scope": scope,
        }
        if client_secret:
            out["client_secret"] = client_secret
        return _json_response(201, out)

    if segment == "authorize":
        if method != "GET":
            return _json_response(405, {"error": "method_not_allowed"})

        def _auth_error(error: str, description: str, state: str = ""):
            if client and redirect_uri in (client.get("redirect_uris") or []):
                params = {"error": error, "error_description": description[:300]}
                if state:
                    params["state"] = state
                return 302, {"Location": f"{redirect_uri}?{urlencode(params)}", "Cache-Control": "no-store"}, b""
            return _json_response(400, {"error": error, "error_description": description})

        client_id = (query.get("client_id") or [""])[0]
        redirect_uri = (query.get("redirect_uri") or [""])[0]
        response_type = (query.get("response_type") or ["code"])[0]
        state = (query.get("state") or [""])[0]
        challenge = (query.get("code_challenge") or [""])[0]
        challenge_method = (query.get("code_challenge_method") or [""])[0]
        resource = (query.get("resource") or [""])[0]
        client = _find_oauth_client(client_id)
        if not client:
            return _json_response(400, {"error": "invalid_client", "error_description": "Unknown client_id"})
        if redirect_uri not in (client.get("redirect_uris") or []):
            return _auth_error("invalid_request", "redirect_uri is not registered for this client", state)
        if response_type != "code":
            return _auth_error("unsupported_response_type", "Only response_type=code is supported", state)
        if not state:
            return _json_response(400, {"error": "invalid_request", "error_description": "state is required"})
        if not re.fullmatch(r"[A-Za-z0-9_-]{43,128}", challenge) or challenge_method != "S256":
            return _json_response(400, {"error": "invalid_request", "error_description": "PKCE with a valid S256 code_challenge is required"})
        username = (query.get("username") or [""])[0].strip()
        resource_username = ""
        if resource:
            try:
                parsed = urlparse(resource)
                rparts = [p for p in parsed.path.split("/") if p]
            except Exception:
                parsed = None
                rparts = []
            resource_username = ""
            if rparts and "mcp" in rparts:
                mcp_idx = rparts.index("mcp")
                if mcp_idx > 0:
                    resource_username = unquote(rparts[mcp_idx - 1])
            if parsed and parsed.scheme in ("http", "https") and parsed.hostname:
                if resource_username:
                    username = resource_username
            else:
                return _auth_error("invalid_request", "resource must be an MCP endpoint URL", state)

        # Fallback: match resource URL against all users' MCP endpoints
        # (helps when clients send only the base URL without /<user>/mcp path)
        if not username:
            users = _users()
            base = _base_url(headers)
            matches = []
            for uid, rec in (users or {}).items():
                if isinstance(rec, dict):
                    owner = str(rec.get("username") or uid).strip().lower()
                    mcp_url = f"{base}/{owner}/mcp"
                    if resource.rstrip("/") and mcp_url.startswith(resource.rstrip("/") + "/") or mcp_url == resource.rstrip("/"):
                        matches.append(owner)
            if len(matches) == 1:
                username = matches[0]
            elif len(matches) > 1:
                return _auth_error("invalid_request", "multiple workspaces match this resource; username is required", state)

        if username and resource_username and username != resource_username:
            return _auth_error("invalid_request", "username does not match resource", state)
        if not username:
            return _auth_error("invalid_request", "resource or username is required", state)
        users = _users()
        uid, user = _find_user_any(users, username)
        if not uid or not user:
            return _auth_error("invalid_request", "Unknown workspace", state)
        owner = _owner_username(uid, user)
        req = {
            "requestId": f"req_{secrets.token_hex(12)}",
            "clientId": client_id,
            "clientName": client.get("client_name") or "ChatGPT",
            "redirectUri": redirect_uri,
            "state": state,
            "codeChallenge": challenge,
            "resource": resource,
            "username": owner,
            "uid": uid,
            "createdAt": time.time(),
        }
        _OAUTH_PENDING[req["requestId"]] = req
        core._db_save_state(f"oauth_pending:{req['requestId']}", req)
        return _html_response(200, _consent_html(req), {"X-Frame-Options": "DENY"})

    if segment == "approve":
        if method != "POST":
            return _json_response(405, {"error": "method_not_allowed"})
        payload = _parse_body(body) or {}
        users = _users()
        uid, user = core._auth_user(payload, headers, users)
        if not uid or not user:
            return _json_response(401, {"ok": False, "error": "Sign in as the workspace owner to approve"})
        request_id = str(payload.get("request_id") or "")
        req = _OAUTH_PENDING.get(request_id)
        if req is None:
            loaded = core._db_load_state(f"oauth_pending:{request_id}")
            req = loaded if isinstance(loaded, dict) else None
        if not req:
            return _json_response(400, {"ok": False, "error": "Unknown or expired authorization request"})
        owner = _owner_username(uid, user)
        if str(req.get("uid")) != str(uid) or str(req.get("username")).lower() != owner.lower():
            return _json_response(403, {"ok": False, "error": "Only the owner of this workspace can approve this connection"})
        oauth = _oauth_global()
        code = secrets.token_urlsafe(32)
        code_hash = _hash_secret(code)
        oauth["codes"].append({
            "hash": code_hash,
            "clientId": req["clientId"],
            "uid": uid,
            "redirectUri": req["redirectUri"],
            "codeChallenge": req["codeChallenge"],
            "resource": req.get("resource") or "",
            "username": req.get("username"),
            "expiresAt": time.time() + 300,
            "used": False,
        })
        _save_oauth_global()
        _OAUTH_PENDING.pop(request_id, None)
        sep = "&" if "?" in req["redirectUri"] else "?"
        params = {"code": code}
        if req.get("state"):
            params["state"] = req["state"]
        redirect_to = req["redirectUri"] + sep + urlencode(params)
        return _json_response(200, {"ok": True, "redirect_to": redirect_to})
    if segment == "token":
        if method != "POST":
            return _json_response(405, {"error": "method_not_allowed"})
        params = _oauth_form_params(body, headers)
        grant_type = params.get("grant_type") or ""
        client_id = params.get("client_id") or ""
        basic_id, basic_secret = _basic_client_credentials(headers)
        if basic_id:
            client_id = basic_id
        client = _find_oauth_client(client_id)
        if not client:
            return _json_response(400, {"error": "invalid_client", "error_description": "Unknown client_id"})
        provided_secret = basic_secret if basic_id else (params.get("client_secret") or "")
        if client.get("token_endpoint_auth_method") != "none":
            if not provided_secret or not core.hmac.compare_digest(_hash_secret(provided_secret), str(client.get("client_secret_hash") or "")):
                return _json_response(401, {"error": "invalid_client", "error_description": "Invalid client_secret"})
        if grant_type == "authorization_code" and "authorization_code" not in (client.get("grant_types") or []):
            return _json_response(400, {"error": "unsupported_grant_type"})
        if grant_type == "refresh_token" and "refresh_token" not in (client.get("grant_types") or []):
            return _json_response(400, {"error": "unsupported_grant_type"})
        if grant_type == "authorization_code":
            code_hash = _hash_secret(params.get("code") or "")
            oauth = _oauth_global()
            record = next((c for c in oauth["codes"] if core.hmac.compare_digest(str(c.get("hash")), code_hash)), None)
            if not record or record.get("used") or float(record.get("expiresAt") or 0) < time.time():
                return _json_response(400, {"error": "invalid_grant", "error_description": "Invalid or expired authorization code"})
            if str(record.get("clientId")) != str(client_id):
                return _json_response(400, {"error": "invalid_grant", "error_description": "Code was issued to another client"})
            if params.get("redirect_uri") and params.get("redirect_uri") != record.get("redirectUri"):
                return _json_response(400, {"error": "invalid_grant", "error_description": "redirect_uri mismatch"})
            verifier = params.get("code_verifier") or ""
            if not verifier or _pkce_challenge(verifier) != record.get("codeChallenge"):
                return _json_response(400, {"error": "invalid_grant", "error_description": "PKCE verification failed"})
            record["used"] = True
            uid = str(record.get("uid"))
            tenant = get_tenant(uid)
            tokens = _issue_tokens(tenant, uid, client, scope="mcp")
            save_tenant(uid, tenant)
            _save_oauth_global()
            return _json_response(200, tokens)
        if grant_type == "refresh_token":
            refresh_hash = _hash_secret(params.get("refresh_token") or "")
            oauth = _oauth_global()
            uid = (oauth.get("refresh") or {}).get(refresh_hash)
            if not uid:
                return _json_response(400, {"error": "invalid_grant", "error_description": "Invalid refresh token"})
            tenant = get_tenant(str(uid))
            record = next((t for t in (tenant.get("oauth") or {}).get("tokens") or []
                           if core.hmac.compare_digest(str(t.get("refreshHash")), refresh_hash)), None)
            if not record or record.get("revoked") or float(record.get("refreshExpiresAt") or 0) < time.time():
                return _json_response(400, {"error": "invalid_grant", "error_description": "Refresh token has been revoked or expired"})
            if str(record.get("clientId")) != str(client_id):
                return _json_response(400, {"error": "invalid_grant", "error_description": "Refresh token belongs to another client"})
            record["revoked"] = True
            (oauth.get("refresh") or {}).pop(refresh_hash, None)
            tokens = _issue_tokens(tenant, str(uid), client, scope=str(record.get("scope") or "mcp"))
            save_tenant(str(uid), tenant)
            _save_oauth_global()
            return _json_response(200, tokens)
        return _json_response(400, {"error": "unsupported_grant_type"})

    if segment == "revoke":
        if method != "POST":
            return _json_response(405, {"error": "method_not_allowed"})
        params = _oauth_form_params(body, headers)
        client_id = params.get("client_id") or ""
        basic_id, basic_secret = _basic_client_credentials(headers)
        if basic_id:
            client_id = basic_id
        client = _find_oauth_client(client_id)
        if client and client.get("token_endpoint_auth_method") != "none":
            provided = basic_secret if basic_id else (params.get("client_secret") or "")
            if not provided or not core.hmac.compare_digest(_hash_secret(provided), str(client.get("client_secret_hash") or "")):
                return _json_response(401, {"error": "invalid_client", "error_description": "Invalid client_secret"})
        token = params.get("token") or ""
        if token and client:
            token_hash = _hash_secret(token)
            oauth = _oauth_global()
            uid = (oauth.get("access") or {}).get(token_hash) or (oauth.get("refresh") or {}).get(token_hash)
            if uid:
                tenant = get_tenant(str(uid))
                for record in (tenant.get("oauth") or {}).get("tokens") or []:
                    if (core.hmac.compare_digest(str(record.get("accessHash") or ""), token_hash)
                            or core.hmac.compare_digest(str(record.get("refreshHash") or ""), token_hash)):
                        record["revoked"] = True
                (oauth.get("access") or {}).pop(token_hash, None)
                (oauth.get("refresh") or {}).pop(token_hash, None)
                save_tenant(str(uid), tenant)
                _save_oauth_global()
        return _json_response(200, {"ok": True})
    return _json_response(404, {"error": "not_found"})


# ---------------------------------------------------------------------------
# MCP gateway endpoint: /<username>/mcp (Streamable HTTP, JSON-RPC 2.0)
# ---------------------------------------------------------------------------

def _challenge_headers(base: str, username: str) -> Dict[str, str]:
    resource_meta = f"{base}/.well-known/oauth-protected-resource/{quote(username, safe='')}/mcp"
    return {"WWW-Authenticate": f'Bearer resource_metadata="{resource_meta}"'}


def _mcp_unauthorized(base: str, username: str, headers: Optional[Dict[str, str]] = None) -> Tuple[int, Dict[str, str], bytes]:
    presented = bool(core._header(headers or {}, "authorization"))
    error = "invalid_token" if presented else "unauthorized"
    description = "Invalid or expired access token" if presented else "Authentication required"
    resource_meta = f"{base}/.well-known/oauth-protected-resource/{quote(username, safe='')}/mcp"
    challenge = (
        f'Bearer realm="{username}", error="{error}", '
        f'error_description="{description}", scope="mcp", resource_metadata="{resource_meta}"'
    )
    return _json_response(401, {"error": error, "error_description": description}, {"WWW-Authenticate": challenge})


def _authenticate_gateway(tenant: Dict[str, Any], headers: Optional[Dict[str, str]]) -> Optional[Dict[str, Any]]:
    auth = core._header(headers, "authorization")
    if not auth.lower().startswith("bearer "):
        return None
    token = auth.split(" ", 1)[1].strip()
    if not token:
        return None
    token_hash = _hash_secret(token)
    now = time.time()
    for record in (tenant.get("oauth") or {}).get("tokens") or []:
        if not core.hmac.compare_digest(str(record.get("accessHash") or ""), token_hash):
            continue
        if record.get("revoked") or float(record.get("expiresAt") or 0) < now:
            return None
        record["lastUsed"] = now
        client_id = str(record.get("clientId") or "")
        for client in (tenant.get("oauth") or {}).get("clients") or []:
            if str(client.get("clientId")) == client_id:
                client["lastUsed"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
        return record
    return None


def _handle_mcp_gateway(method: str, username: str, body: bytes, headers: Optional[Dict[str, str]]) -> Tuple[int, Dict[str, str], bytes]:
    base = _base_url(headers)
    users = _users()
    uid, user = _find_user_any(users, username)
    if not uid or not user:
        return _json_response(404, {"error": "not_found"})
    tenant = get_tenant(uid)
    token_meta = _authenticate_gateway(tenant, headers)
    if not token_meta:
        return _mcp_unauthorized(base, username, headers)
    token_meta["uid"] = uid
    save_tenant(uid, tenant)
    if method == "GET":
        return _json_response(405, {"error": "SSE stream not supported; use POST"})
    if method == "DELETE":
        return _json_response(200, {"ok": True})
    if method != "POST":
        return _json_response(405, {"error": "method_not_allowed"})
    try:
        data = json.loads(body.decode("utf-8") or "{}")
    except Exception:
        return _json_response(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})

    messages = data if isinstance(data, list) else [data]
    responses: List[Dict[str, Any]] = []
    ip = (core._header(headers, "x-forwarded-for").split(",")[0].strip() if core._header(headers, "x-forwarded-for") else "")
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        req_id = msg.get("id")
        rpc_method = str(msg.get("method") or "")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        if req_id is None and rpc_method.startswith("notifications/"):
            continue
        if rpc_method == "initialize":
            result: Any = {
                "protocolVersion": params.get("protocolVersion") or "2025-03-26",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "dhamotharan — DAM WhatsApp Agent MCP", "version": "1.0.0"},
                "instructions": "Use the tools enabled in this GroupAgent MCP link.",
            }
        elif rpc_method == "ping":
            result = {}
        elif rpc_method == "tools/list":
            defs = gateway_tool_definitions(tenant, fetch=True)
            save_tenant(uid, tenant)
            result = {
                "tools": [
                    {
                        "name": d["name"],
                        "description": d.get("description") or "",
                        "inputSchema": d.get("inputSchema") or {"type": "object", "properties": {}},
                        "annotations": {"readOnlyHint": bool(d.get("readOnly"))},
                    }
                    for d in defs
                ]
            }
        elif rpc_method == "tools/call":
            tool_name = str(params.get("name") or "")
            arguments = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
            defs = gateway_tool_definitions(tenant, fetch=False)
            definition = next((d for d in defs if d["name"] == tool_name), None)
            if not definition:
                result = {"content": [{"type": "text", "text": f"Tool '{tool_name}' is not enabled in this MCP link."}], "isError": True}
            else:
                outcome = execute_gateway_tool(tenant, definition, arguments, token_meta=token_meta, ip=ip)
                save_tenant(uid, tenant)
                result = {"content": [{"type": "text", "text": str(outcome.get("text") or "")}], "isError": not bool(outcome.get("ok"))}
        elif rpc_method == "resources/list":
            result = {"resources": []}
        elif rpc_method == "prompts/list":
            result = {"prompts": []}
        else:
            if req_id is None:
                continue
            responses.append({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {rpc_method}"}})
            continue
        if req_id is not None:
            responses.append({"jsonrpc": "2.0", "id": req_id, "result": result})
    if not responses:
        return 202, {**core.CORS_HEADERS, "Cache-Control": "no-store"}, b""
    out: Any = responses[0] if not isinstance(data, list) else responses
    extra = {"Mcp-Session-Id": f"sess_{_hash_secret(username)[:16]}"}
    return _json_response(200, out, extra)


# ---------------------------------------------------------------------------
# Entry point called early from core.route()
# ---------------------------------------------------------------------------

def handle_route(method: str, path: str, query: Dict[str, List[str]], body: bytes,
                 headers: Optional[Dict[str, str]]) -> Optional[Tuple[int, Dict[str, str], bytes]]:
    clean = (path or "/").split("?")[0].rstrip("/") or "/"
    parts = [p for p in clean.split("/") if p]
    method = (method or "GET").upper()

    # Page routes are rendered from the shared Django base.html + per-page
    # templates. Lazy import keeps core.route usable without Django at import.
    from web import views as web_views

    template = web_views.page_template_for_path(clean)
    if template:
        if method not in ("GET", "HEAD"):
            return _json_response(405, {"error": "method_not_allowed"})
        try:
            markup = web_views.render_page_html(template)
        except Exception as exc:
            print("Page template render error:", str(exc)[:180])
            return _json_response(404, {"error": "page not found"})
        return _html_response(200, markup)

    if len(parts) >= 2 and parts[0] == "api" and parts[1] == "tenant":
        return _handle_tenant_api(method, clean, query, body, headers)

    if len(parts) >= 2 and parts[0] == "hook":
        return handle_group_hook(method, unquote(parts[1]), body, headers)

    if parts and parts[0] == ".well-known":
        base = _base_url(headers)
        if len(parts) >= 2 and parts[1] == "oauth-protected-resource":
            username = unquote(parts[-2]) if len(parts) >= 4 and parts[-1] == "mcp" else ""
            resource = f"{base}/{username}/mcp" if username else base
            return _json_response(200, {
                "resource": resource,
                "authorization_servers": [base],
                "bearer_methods_supported": ["header"],
                "scopes_supported": ["mcp"],
            })
        if len(parts) >= 2 and parts[1] == "oauth-authorization-server":
            return _json_response(200, _oauth_metadata(base))
        return _json_response(404, {"error": "not_found"})

    if len(parts) == 2 and parts[0] == "oauth" and parts[1] in ("register", "authorize", "approve", "token"):
        return _handle_oauth(method, clean, query, body, headers)

    if len(parts) == 2 and parts[1] == "mcp" and parts[0] != "api":
        return _handle_mcp_gateway(method, unquote(parts[0]), body, headers)

    return None
