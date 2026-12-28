"""Keep sign-in tokens out of the server's own access log.

The live connection carries its token in the URL, because a browser can't send
headers when it opens a socket, and uvicorn logs that URL in full.
"""

from __future__ import annotations

import logging
import re

_TOKEN = re.compile(r"((?:^|[?&])token=)[^&\s\"']+", re.IGNORECASE)


class HideTokens(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(_TOKEN.sub(r"\1[hidden]", arg) if isinstance(arg, str) else arg for arg in record.args)
        return True


def hide_tokens_in_logs() -> None:
    # access: requests. error: where uvicorn writes the sockets it accepts.
    for name in ("uvicorn.access", "uvicorn.error"):
        logger = logging.getLogger(name)
        if not any(isinstance(existing, HideTokens) for existing in logger.filters):
            logger.addFilter(HideTokens())
