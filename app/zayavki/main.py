"""Точка входа: uvicorn zayavki.main:app"""
from . import web  # noqa: F401  регистрирует страницы
from .tools import mcp

app = mcp.streamable_http_app(host="0.0.0.0")
