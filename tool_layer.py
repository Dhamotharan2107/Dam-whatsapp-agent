"""Unified tool layer: MCP (official SDK) + REST endpoints.

Every source is normalised into the same internal descriptor::

    {name, description, inputSchema, readOnly, sourceId, kind, meta}

and converted to OpenAI-style ``tools`` for the NVIDIA function-calling loop.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

import security


MAX_TOOL_RESULT_CHARS = 8192
DEFAULT_TIMEOUT = 12.0


def truncate_result(text: Any, limit: int = MAX_TOOL_RESULT_CHARS) -> str:
    value = text if isinstance(text, str) else json.dumps(text, ensure_ascii=False)
    if len(value) <= limit:
        return value
    return value[: max(0, limit - 20)] + "\n...[truncated]"


# ---------------------------------------------------------------------------
# REST
# ---------------------------------------------------------------------------

def _schema_from_params(params: Any, path: str = "") -> Dict[str, Any]:
    properties: Dict[str, Any] = {}
    required: List[str] = []
    if isinstance(params, dict):
        items = params.items()
    elif isinstance(params, list):
        items = [(str(item), "string") for item in params]
    else:
        items = []
    for name, spec in items:
        key = str(name).strip()
        if not key:
            continue
        desc = ""
        ptype = "string"
        if isinstance(spec, dict):
            ptype = str(spec.get("type") or "string")
            desc = str(spec.get("description") or "")
        elif isinstance(spec, str):
            low = spec.lower()
            if "int" in low:
                ptype = "integer"
            elif "number" in low or "float" in low:
                ptype = "number"
            elif "bool" in low:
                ptype = "boolean"
            desc = spec
        if ptype not in ("string", "integer", "number", "boolean", "object", "array"):
            ptype = "string"
        properties[key] = {"type": ptype, **({"description": desc} if desc else {})}
        if "optional" not in desc.lower():
            required.append(key)
    for placeholder in re.findall(r"\{([A-Za-z0-9_.-]+)\}", path or ""):
        if placeholder not in properties:
            properties[placeholder] = {"type": "string"}
        if placeholder not in required:
            required.append(placeholder)
    schema: Dict[str, Any] = {"type": "object", "properties": properties}
    if required:
        schema["required"] = required
    return schema


def build_rest_tools(base_url: str, endpoints: Any, read_only: bool = True) -> List[Dict[str, Any]]:
    if isinstance(endpoints, str):
        try:
            endpoints = json.loads(endpoints)
        except Exception:
            endpoints = []
    if not isinstance(endpoints, list):
        endpoints = []
    tools: List[Dict[str, Any]] = []
    seen = set()
    for endpoint in endpoints:
        if not isinstance(endpoint, dict):
            continue
        name = str(endpoint.get("name") or "").strip()
        path = str(endpoint.get("path") or "").strip()
        method = str(endpoint.get("method") or "GET").strip().upper()
        if not name or method not in ("GET", "POST", "PUT", "PATCH", "DELETE"):
            continue
        if name in seen:
            continue
        seen.add(name)
        description = str(endpoint.get("description") or f"{method} {path}").strip()
        is_read = method == "GET"
        tools.append({
            "name": name,
            "description": description,
            "inputSchema": _schema_from_params(endpoint.get("params"), path),
            "readOnly": is_read,
            "kind": "rest",
            "meta": {
                "method": method,
                "path": path,
                "baseUrl": str(base_url or "").rstrip("/"),
            },
        })
    return tools


def call_rest_tool(tool: Dict[str, Any], args: Dict[str, Any], headers: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    meta = tool.get("meta") or {}
    base_url = str(meta.get("baseUrl") or "").rstrip("/")
    path = str(meta.get("path") or "")
    method = str(meta.get("method") or "GET").upper()
    if not base_url:
        raise ValueError("REST base URL is missing")
    args = dict(args or {})
    used = set()

    def fill(match: "re.Match[str]") -> str:
        key = match.group(1)
        if key not in args:
            raise ValueError(f"Missing path parameter: {key}")
        used.add(key)
        return quote(str(args[key]), safe="")

    rendered_path = re.sub(r"\{([A-Za-z0-9_.-]+)\}", fill, path)
    if rendered_path.startswith("http://") or rendered_path.startswith("https://"):
        url = rendered_path
    else:
        if not rendered_path.startswith("/"):
            rendered_path = "/" + rendered_path
        url = base_url + rendered_path
    leftover = {k: v for k, v in args.items() if k not in used}
    params = None
    json_body = None
    if method == "GET":
        params = leftover or None
    elif leftover:
        json_body = leftover
    request_headers = {"Accept": "application/json, text/plain, */*"}
    if headers:
        request_headers.update(headers)
    status, resp_headers, body = security.safe_request(
        method, url,
        headers=request_headers,
        params=params,
        json_body=json_body,
        timeout=DEFAULT_TIMEOUT,
    )
    text = body.decode("utf-8", errors="replace") if isinstance(body, bytes) else str(body or "")
    if status >= 400:
        return {"ok": False, "status": status, "text": truncate_result(text or f"HTTP {status}")}
    # Prefer compact JSON when the response is JSON.
    try:
        parsed = json.loads(text)
        compact = json.dumps(parsed, ensure_ascii=False)
        return {"ok": True, "status": status, "text": truncate_result(compact), "json": parsed}
    except Exception:
        return {"ok": True, "status": status, "text": truncate_result(text)}


# ---------------------------------------------------------------------------
# MCP client (official mcp Python SDK, Streamable HTTP / SSE / stdio)
# ---------------------------------------------------------------------------

def _mcp_auth_headers(auth: str, token: str) -> Dict[str, str]:
    if auth in ("bearer", "oauth") and token:
        return {"Authorization": f"Bearer {token}"}
    if auth == "header" and token:
        # Custom auth header: "Header-Name: value"
        if ":" in token:
            name, value = token.split(":", 1)
            return {name.strip(): value.strip()}
        return {"Authorization": token}
    return {}


async def _with_mcp_session(spec: Dict[str, Any], callback):
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    transport = str(spec.get("transport") or "http").strip().lower()
    url = str(spec.get("url") or "").strip()
    auth = str(spec.get("auth") or "none").lower()
    token = str(spec.get("authValue") or "")
    headers = _mcp_auth_headers(auth, token)

    async def run_session(read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            return await callback(session)

    if transport == "stdio":
        command = str(spec.get("command") or "").strip()
        if not command:
            raise ValueError("A command is required for stdio transport")
        parts = command.split()
        params = StdioServerParameters(command=parts[0], args=parts[1:])
        async with stdio_client(params) as (read_stream, write_stream):
            return await run_session(read_stream, write_stream)

    if not url:
        raise ValueError("A URL is required for HTTP/SSE transport")
    # Validate before opening the SDK transport; the SDK also refuses
    # cross-origin redirects.
    security.validate_url(url)
    if transport == "sse":
        from mcp.client.sse import sse_client

        async with sse_client(url, headers=headers or None) as (read_stream, write_stream):
            return await run_session(read_stream, write_stream)

    from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

    http_client = create_mcp_http_client(headers=headers or None)
    async with http_client:
        async with streamable_http_client(url, http_client=http_client) as (read_stream, write_stream):
            return await run_session(read_stream, write_stream)


def _run_async(coro):
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    # Called from an already-running loop (e.g. an async test runner): run in a
    # private thread with its own event loop.
    import concurrent.futures

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


def _sse_json_messages(text: str) -> List[Any]:
    """Extract JSON-RPC messages from a text/event-stream body."""
    messages: List[Any] = []
    data_lines: List[str] = []
    for line in text.splitlines() + [""]:
        if not line.strip():
            if data_lines:
                raw = "\n".join(data_lines).strip()
                data_lines = []
                if raw and raw != "[DONE]":
                    try:
                        messages.append(json.loads(raw))
                    except Exception:
                        pass
            continue
        if line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
    return messages


def _direct_mcp_rpc(url: str, headers: Dict[str, str], session_id: str,
                    payload: Dict[str, Any], expect_response: bool = True) -> Tuple[Any, str]:
    """Minimal Streamable-HTTP JSON-RPC fallback (used if the SDK transport fails)."""
    request_headers = dict(headers)
    request_headers.setdefault("Content-Type", "application/json")
    request_headers.setdefault("Accept", "application/json, text/event-stream")
    if session_id:
        request_headers["Mcp-Session-Id"] = session_id
    status, resp_headers, body = security.safe_request(
        "POST", url, headers=request_headers, json_body=payload, timeout=DEFAULT_TIMEOUT + 3,
    )
    lower_headers = {str(k).lower(): str(v) for k, v in (resp_headers or {}).items()}
    new_session = lower_headers.get("mcp-session-id") or session_id
    if status >= 400:
        detail = body.decode("utf-8", errors="replace")[:200] if isinstance(body, bytes) else str(body)[:200]
        raise RuntimeError(f"MCP HTTP {status}: {detail}")
    if not expect_response or status == 202 or not body:
        return None, new_session
    text = body.decode("utf-8", errors="replace") if isinstance(body, bytes) else str(body)
    content_type = lower_headers.get("content-type", "").lower()
    request_id = payload.get("id")
    messages: List[Any]
    if "text/event-stream" in content_type or text.lstrip().startswith(("event:", "data:")):
        messages = _sse_json_messages(text)
    else:
        try:
            parsed = json.loads(text)
            messages = parsed if isinstance(parsed, list) else [parsed]
        except Exception:
            raise RuntimeError(f"MCP returned non-JSON response: {text[:200]}")
    for message in messages:
        if isinstance(message, dict) and message.get("id") == request_id:
            if message.get("error"):
                err = message.get("error") or {}
                raise RuntimeError(str(err.get("message") if isinstance(err, dict) else err))
            return message.get("result") or {}, new_session
    if messages and isinstance(messages[0], dict) and "result" in messages[0]:
        return messages[0].get("result") or {}, new_session
    raise RuntimeError("MCP response did not contain the requested JSON-RPC result")


def _direct_mcp_session(url: str, headers: Dict[str, str], callback):
    """Initialize a direct Streamable-HTTP MCP session and run callback(session_id, rpc)."""
    session_id = ""
    init, session_id = _direct_mcp_rpc(url, headers, session_id, {
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "dam-whatsapp-agent", "version": "1.0"},
        },
    })
    version = ""
    if isinstance(init, dict):
        version = str(init.get("protocolVersion") or "")
    if version:
        headers = {**headers, "MCP-Protocol-Version": version}
    _direct_mcp_rpc(url, headers, session_id, {
        "jsonrpc": "2.0", "method": "notifications/initialized",
    }, expect_response=False)
    return callback(session_id, lambda payload: _direct_mcp_rpc(url, headers, session_id, payload)[0])


def _direct_mcp_list_tools(spec: Dict[str, Any]) -> List[Dict[str, Any]]:
    headers = _mcp_auth_headers(str(spec.get("auth") or "none").lower(), str(spec.get("authValue") or ""))
    result = _direct_mcp_session(str(spec.get("url") or "").strip(), headers,
                                 lambda _sid, rpc: rpc({
                                     "jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {},
                                 }))
    return _normalise_mcp_tools(result.get("tools") if isinstance(result, dict) else result)


def _normalise_mcp_tools(raw_tools: Any) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for tool in raw_tools or []:
        if hasattr(tool, "model_dump"):
            data = tool.model_dump(by_alias=True, exclude_none=True)
        elif isinstance(tool, dict):
            data = tool
        else:
            data = {
                "name": getattr(tool, "name", ""),
                "description": getattr(tool, "description", "") or "",
                "inputSchema": getattr(tool, "inputSchema", None) or {"type": "object", "properties": {}},
            }
        name = str(data.get("name") or "").strip()
        if not name:
            continue
        schema = data.get("inputSchema") or data.get("input_schema") or {"type": "object", "properties": {}}
        annotations = data.get("annotations") or {}
        if hasattr(annotations, "model_dump"):
            annotations = annotations.model_dump()
        out.append({
            "name": name,
            "description": str(data.get("description") or "").strip(),
            "inputSchema": schema if isinstance(schema, dict) else {"type": "object", "properties": {}},
            "readOnlyHint": bool(annotations.get("readOnlyHint")) if isinstance(annotations, dict) else False,
        })
    return out


def mcp_list_tools(spec: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Connect with the official SDK, initialise, and return list_tools()."""

    async def callback(session):
        result = await session.list_tools()
        return _normalise_mcp_tools(getattr(result, "tools", None) or [])

    transport = str(spec.get("transport") or "http").strip().lower()
    try:
        return _run_async(_with_mcp_session(spec, callback))
    except Exception as exc:
        if transport not in ("http", "streamable-http", "streamable_http"):
            raise
        try:
            return _direct_mcp_list_tools(spec)
        except Exception as fallback_exc:
            raise RuntimeError(
                f"{str(exc)[:180]} (direct HTTP fallback: {str(fallback_exc)[:180]})"
            ) from fallback_exc


def mcp_call_tool(spec: Dict[str, Any], name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
    """Call one MCP tool through the official SDK and normalise the result."""

    async def callback(session):
        result = await session.call_tool(name, arguments or {})
        if hasattr(result, "model_dump"):
            data = result.model_dump(by_alias=True, exclude_none=True)
        elif isinstance(result, dict):
            data = result
        else:
            data = {}
        parts: List[str] = []
        for item in data.get("content") or []:
            if isinstance(item, dict):
                if item.get("type") == "text" and item.get("text") is not None:
                    parts.append(str(item.get("text")))
                else:
                    parts.append(json.dumps(item, ensure_ascii=False))
            else:
                text = getattr(item, "text", None)
                if text is not None:
                    parts.append(str(text))
                else:
                    parts.append(str(item))
        structured = data.get("structuredContent")
        if not parts and structured is not None:
            parts.append(json.dumps(structured, ensure_ascii=False))
        text = "\n".join(parts).strip() or "(empty result)"
        return {
            "ok": not bool(data.get("isError")),
            "text": truncate_result(text),
        }

    transport = str(spec.get("transport") or "http").strip().lower()
    try:
        return _run_async(_with_mcp_session(spec, callback))
    except Exception as exc:
        if transport not in ("http", "streamable-http", "streamable_http"):
            raise
        try:
            headers = _mcp_auth_headers(str(spec.get("auth") or "none").lower(), str(spec.get("authValue") or ""))
            result = _direct_mcp_session(str(spec.get("url") or "").strip(), headers,
                                         lambda _sid, rpc: rpc({
                                             "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                             "params": {"name": name, "arguments": arguments or {}},
                                         }))
            data = result if isinstance(result, dict) else {}
            parts: List[str] = []
            for item in data.get("content") or []:
                if isinstance(item, dict):
                    if item.get("type") == "text" and item.get("text") is not None:
                        parts.append(str(item.get("text")))
                    else:
                        parts.append(json.dumps(item, ensure_ascii=False))
                else:
                    parts.append(str(item))
            structured = data.get("structuredContent")
            if not parts and structured is not None:
                parts.append(json.dumps(structured, ensure_ascii=False))
            return {"ok": not bool(data.get("isError")), "text": truncate_result("\n".join(parts).strip() or "(empty result)")}
        except Exception as fallback_exc:
            raise RuntimeError(
                f"{str(exc)[:180]} (direct HTTP fallback: {str(fallback_exc)[:180]})"
            ) from fallback_exc


# ---------------------------------------------------------------------------
# Internal descriptor -> execution / OpenAI schema
# ---------------------------------------------------------------------------

def internal_tool(source_id: str, kind: str, raw: Dict[str, Any], *, read_only: bool,
                  source_name: str = "", gateway_name: Optional[str] = None) -> Dict[str, Any]:
    schema = raw.get("inputSchema") or raw.get("input_schema") or {"type": "object", "properties": {}}
    if not isinstance(schema, dict):
        schema = {"type": "object", "properties": {}}
    return {
        "name": str(raw.get("name") or "").strip(),
        "description": str(raw.get("description") or "").strip(),
        "inputSchema": schema,
        "readOnly": bool(read_only),
        "sourceId": source_id,
        "sourceName": source_name,
        "kind": kind,
        "gatewayName": gateway_name,
        "meta": raw.get("meta") or {},
        "raw": raw,
    }


def to_openai_tool(tool: Dict[str, Any], name: Optional[str] = None) -> Dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name or str(tool.get("name") or ""),
            "description": str(tool.get("description") or "")[:1024],
            "parameters": tool.get("inputSchema") or {"type": "object", "properties": {}},
        },
    }
