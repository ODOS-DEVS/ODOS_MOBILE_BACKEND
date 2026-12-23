"""Accept Brevo's transactional-email JSON and relay it to Mailpit over SMTP.

--- Why this exists ---

`email_service.send_transactional_email` POSTs to Brevo's HTTP API. It does not speak SMTP, so
a mail catcher on its own has nothing to receive. And with Brevo unconfigured the send raises
`RuntimeError`, `auth_controller` catches and logs it, and the email verification code is
stored only as a HASH (`users.email_verification_code_hash`) — so there is no way to learn the
code and no way to finish signing up locally.

This bridge closes that gap without weakening anything: the application runs its real email
code path, against a real HTTP endpoint, and the message lands in an inbox you can read.
Nothing is mocked inside the application.

Deliberately stdlib-only — no pip install, so the image is Python plus this file. A mail stub
is not worth a dependency tree to audit.
"""

from __future__ import annotations

import email.message
import email.utils
import json
import logging
import os
import smtplib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("mailbridge")

SMTP_HOST = os.environ.get("SMTP_HOST", "mailpit")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "1025"))
#: Cap on a single request body. Brevo's own limit is far larger, but this stub only ever
#: receives ODOS's own transactional mail and an unbounded read is a trivial way to wedge it.
MAX_BODY_BYTES = 12 * 1024 * 1024


def _addr(entry: dict) -> str:
    """Format one Brevo recipient/sender object as an RFC 5322 address."""
    address = (entry or {}).get("email", "")
    name = (entry or {}).get("name")
    return email.utils.formataddr((name, address)) if name else address


class Handler(BaseHTTPRequestHandler):
    # Quieten the default per-request stderr line; the handler logs what matters itself.
    def log_message(self, fmt, *args):
        pass

    def _json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        # So `docker compose ps` / a healthcheck has something to hit.
        if self.path == "/healthz":
            self._json(200, {"status": "ok", "relay": f"{SMTP_HOST}:{SMTP_PORT}"})
        else:
            self._json(404, {"message": "Only POST /v3/smtp/email is implemented."})

    def do_POST(self) -> None:
        if not self.path.startswith("/v3/smtp/email"):
            self._json(404, {"message": "Only POST /v3/smtp/email is implemented."})
            return

        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY_BYTES:
            self._json(413, {"message": "Payload too large."})
            return

        try:
            payload = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            # Brevo answers 400 on malformed JSON; mirroring that keeps the application's
            # error handling on the same path it would take against the real API.
            self._json(400, {"code": "invalid_parameter", "message": "Malformed JSON body."})
            return

        sender = _addr(payload.get("sender") or {})
        recipients = [_addr(entry) for entry in (payload.get("to") or []) if entry.get("email")]
        if not recipients:
            self._json(400, {"code": "invalid_parameter", "message": "No recipient."})
            return

        message = email.message.EmailMessage()
        message["From"] = sender or "local@odos.test"
        message["To"] = ", ".join(recipients)
        message["Subject"] = payload.get("subject") or "(no subject)"
        message["Date"] = email.utils.formatdate(localtime=True)
        message["Message-ID"] = email.utils.make_msgid(domain="odos.local")

        # Plain text as the body with HTML as the alternative, so Mailpit shows the rendered
        # version by default and the text part stays inspectable.
        message.set_content(payload.get("textContent") or "")
        if payload.get("htmlContent"):
            message.add_alternative(payload["htmlContent"], subtype="html")

        try:
            with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=10) as smtp:
                smtp.send_message(message, from_addr=sender or "local@odos.test", to_addrs=recipients)
        except OSError as exc:
            # 500 rather than a pretend success: a bridge that swallows failures would let a
            # broken local mail path look like a working one.
            logger.error("relay to %s:%s failed: %s", SMTP_HOST, SMTP_PORT, exc)
            self._json(500, {"code": "internal_error", "message": f"SMTP relay failed: {exc}"})
            return

        logger.info("relayed %r to %s", message["Subject"], ", ".join(recipients))
        # 201 exactly: email_service treats anything else as a failure and raises.
        self._json(201, {"messageId": message["Message-ID"]})


if __name__ == "__main__":
    logger.info("mailbridge listening on :8080, relaying to %s:%s", SMTP_HOST, SMTP_PORT)
    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
