"""
Root ASGI entrypoint for local development and Render deployments.

Start locally with:
    uvicorn main:app --reload
"""

from app.main import app

__all__ = ["app"]
