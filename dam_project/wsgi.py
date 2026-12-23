"""WSGI entry point for Django (used by runserver, gunicorn and Vercel)."""

import os

from django.core.wsgi import get_wsgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "dam_project.settings")

application = get_wsgi_application()
app = application
