"""Refuse a request body before it fills the server's memory or disk.

A body is read, and a form's files are written to disk, before any route has
asked who is calling, so the limits inside the routes come too late.
"""

from __future__ import annotations

import jwt
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.security import decode_access_token

#: Everything the apps and sites send as JSON is a few kilobytes.
MAX_BODY_BYTES = 2 * 1024 * 1024
#: A seller application: ten work photos, three shop pictures and a certificate.
MAX_UPLOAD_BYTES = 300 * 1024 * 1024
TOO_LARGE = "That's too much to send at once. Try again with less."


def _may_upload(headers: Headers) -> bool:
    if not headers.get("content-type", "").lower().startswith("multipart/form-data"):
        return False
    scheme, _, token = headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer":
        return False
    try:
        decode_access_token(token.strip())
    except jwt.PyJWTError:
        return False
    return True


class BodyLimitMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        limit = MAX_UPLOAD_BYTES if _may_upload(headers) else MAX_BODY_BYTES
        declared = headers.get("content-length", "")
        if declared.isdecimal() and int(declared[:20]) > limit:
            await JSONResponse({"detail": TOO_LARGE}, status_code=413)(scope, receive, send)
            return

        received = 0

        async def receive_counted() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    raise HTTPException(status_code=413, detail=TOO_LARGE)
            return message

        await self.app(scope, receive_counted, send)
