#!/usr/bin/env python3
"""Check that your NVIDIA key works:  NVIDIA_API_KEY=nvapi-... python3 check_nvidia.py"""
import os
import sys

import core

if not os.environ.get("NVIDIA_API_KEY"):
    sys.exit("Set NVIDIA_API_KEY first.")

print("Model:", core._llm_settings()[2])
answer = core._groq_answer(core.get_agent("recruiter"), "What are your main skills?", [])
print("Reply:", answer) if answer else sys.exit("No reply. See the 'llm error' line above.")

for message in ("I need a website for my shop", "We are hiring a Python developer"):
    core.reset_session("check")
    core.route_message("check", message)
    print(f"{message!r} -> agent:", core._session("check").get("agent") or "not chosen")
