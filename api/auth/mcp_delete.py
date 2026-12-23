"""Django WSGI entry point.

Direct Vercel function routes (for example /api/agent or /api/auth/login) use
this file, which exposes the same Django application as manage.py/dev_server.
The Django URL router forwards the request to the shared Python router/views.
"""

import os
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "dam_project.settings")

from dam_project.wsgi import application  # noqa: E402

app = application
