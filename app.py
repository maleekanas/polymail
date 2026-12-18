"""Vercel entrypoint: Vercel's Python runtime serves the Flask ``app`` defined here.

Run locally with:  flask --app app run --debug   (see README, "Web interface")
"""
from polymail.web import create_app

app = create_app()
