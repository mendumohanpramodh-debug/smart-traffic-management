"""WSGI entry point for gunicorn / production servers."""

from dashboard.app import create_app

app = create_app()
