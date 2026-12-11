"""Entry point for Namecheap shared hosting (cPanel "Setup Python App", Phusion Passenger).

cPanel starts the app from this file. Settings come from the .env file next to
manage.py (see env-sample.txt and DEPLOYMENT.md).
"""
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

from config.wsgi import application  # noqa: E402,F401
