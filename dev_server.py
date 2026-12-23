#!/usr/bin/env python3
"""Local development server (Django runserver wrapper).

    python3 dev_server.py                 # http://localhost:3000
    PORT=8080 python3 dev_server.py
    python3 dev_server.py --noreload

All routing, API endpoints, webhooks and static/public pages are served by
Django; the existing business logic in core.py/group_agent.py is called by the
views in web/views.py. You can also run ``python3 manage.py runserver`` directly.
"""

from __future__ import annotations

import os
import sys


def main() -> None:
    port = os.environ.get("PORT", "3000")
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "dam_project.settings")

    from django.core.management import execute_from_command_line

    argv = [sys.argv[0], "runserver", f"0.0.0.0:{port}"]
    if "--noreload" in sys.argv[1:]:
        argv.append("--noreload")
    execute_from_command_line(argv)


if __name__ == "__main__":
    main()
