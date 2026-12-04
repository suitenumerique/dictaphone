#!/usr/bin/env python
"""
dictaphone's sandbox management script.
"""

import sys
from os import environ

if __name__ == "__main__":
    environ.setdefault("DJANGO_SETTINGS_MODULE", "dictaphone.settings")
    environ.setdefault("DJANGO_CONFIGURATION", "Development")
    environ.setdefault(
        "AUDIT_LOG_SERVICE_NODE_ROLES",
        "web" if sys.argv[1:2] == ["runserver"] else "management",
    )

    from configurations.management import execute_from_command_line

    execute_from_command_line(sys.argv)
