"""Tool calling: pick the right agent per customer and send approved templates."""

import json
import os
import re
import time
from typing import Any, Dict, List, Optional, Tuple

import requests

_CACHE: Dict[str, Tuple[float, List[Dict[str, str]]]] = {}


def allowed_templates() -> Dict[str, str]:
    """``AUTO_TEMPLATES="name: when to send; other: when to send"``."""
    allowed = {}
    for entry in os.environ.get("AUTO_TEMPLATES", "").split(";"):
        name, _, when = entry.partition(":")
        if name.strip():
            allowed[name.strip()] = when.strip()
    return allowed


def fetch_templates(gateway: str, token: str) -> List[Dict[str, str]]:
    """Your WaGate templates that are both allowed and safe to send as they are."""
    allowed = allowed_templates()
    if not allowed or not token:
        return []
    key = f"{gateway}|{token}|{os.environ.get('AUTO_TEMPLATES')}"
    if key in _CACHE and time.time() - _CACHE[key][0] < 300:
        return _CACHE[key][1]
    try:
        r = requests.get(
            f"{gateway.rstrip('/')}/templates",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            timeout=8,
        )
        r.raise_for_status()
        data = r.json()
    except Exception as exc:
        print("template fetch error:", exc)
        return []
    if isinstance(data, dict):
        data = data.get("data") or data.get("templates") or []
    found = []
    for item in data if isinstance(data, list) else []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or item.get("id") or "")
        status = str(item.get("status") or "approved").lower()
        # Templates with {{variables}} are skipped: the model would have to invent values.
        if name not in allowed or status != "approved" or re.search(r"\{\{.+?\}\}", json.dumps(item)):
            continue
        language = item.get("language") or "en"
        if isinstance(language, dict):
            language = language.get("code") or "en"
        found.append({"name": name, "language": str(language), "when": allowed[name]})
    _CACHE[key] = (time.time(), found)
    return found


def _tool(name: str, description: str, argument: str, choices: List[str]) -> Dict[str, Any]:
    return {"type": "function", "function": {
        "name": name,
        "description": description,
        "parameters": {
            "type": "object",
            "properties": {argument: {"type": "string", "enum": choices}},
            "required": [argument],
        },
    }}


def decide(url: str, key: str, model: str, agents: List[Dict[str, Any]], current: str,
           templates: List[Dict[str, str]], history: List[Dict[str, str]],
           text: str) -> Tuple[Optional[str], Optional[Dict[str, str]]]:
    """Return ``(agent_id, template)``; either can be ``None``."""
    ids = [a["id"] for a in agents]
    system = (
        "You route WhatsApp messages. Do not answer the customer.\n"
        "Call select_agent with the agent that fits the latest message. If it is a greeting "
        f"or unclear, keep the current agent: {current}.\nAgents:\n"
        + "\n".join(f"- {a['id']}: {a.get('name', '')}. {a.get('description', '')}" for a in agents)
    )
    tools = [_tool("select_agent", "Choose who handles this customer.", "agent_id", ids)]
    if templates:
        system += (
            "\nAlso call send_template only when the latest message clearly matches one of these:\n"
            + "\n".join(f"- {t['name']}: {t['when']}" for t in templates)
        )
        tools.append(_tool("send_template", "Send an approved template to this customer.",
                           "name", [t["name"] for t in templates]))
    body: Dict[str, Any] = {
        "model": model,
        "messages": [{"role": "system", "content": system}, *history[-6:],
                     {"role": "user", "content": text}],
        "tools": tools,
        "tool_choice": "auto",
        "temperature": 0.1,
        "max_tokens": 200,
        "stream": False,
        "chat_template_kwargs": {"enable_thinking": False},
    }
    try:
        r = requests.post(url, json=body, timeout=15, headers={"Authorization": f"Bearer {key}"})
        r.raise_for_status()
        calls = r.json()["choices"][0]["message"].get("tool_calls") or []
    except Exception as exc:
        print("tool call error:", exc)
        return None, None

    agent_id, template = None, None
    for call in calls:
        try:
            name = call["function"]["name"]
            args = json.loads(call["function"].get("arguments") or "{}")
            if name == "select_agent" and args.get("agent_id") in ids:
                agent_id = args["agent_id"]
            elif name == "send_template":
                template = next((t for t in templates if t["name"] == args.get("name")), template)
        except (KeyError, TypeError, AttributeError, ValueError):
            continue
    return agent_id, template
