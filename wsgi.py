"""Production entry point: gunicorn runs this (see README.md → Deploy to production).

    gunicorn --workers 1 --threads 16 --bind 127.0.0.1:5050 wsgi:app

Keep --workers at 1: the Instagram bot, the background jobs and some in-memory state
(rate limits) live in the process, and a second worker would run them twice.
BOT_AUTOSTART=0 starts the dashboard without the Instagram bot (local testing).
"""
import os

from web_app import app, start_background

start_background(autostart=os.environ.get("BOT_AUTOSTART", "1") != "0")
