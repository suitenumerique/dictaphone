"""
WSGI config for the Dictaphone project.

It exposes the WSGI callable as a module-level variable named ``application``.

For more information on this file, see
https://docs.djangoproject.com/en/3.1/howto/deployment/wsgi/
"""

from os import environ

from configurations.wsgi import get_wsgi_application

environ.setdefault("DJANGO_SETTINGS_MODULE", "dictaphone.settings")
environ.setdefault("DJANGO_CONFIGURATION", "Development")
environ.setdefault("AUDIT_LOG_SERVICE_NODE_ROLES", "web")

application = get_wsgi_application()
