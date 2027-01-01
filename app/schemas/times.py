"""Times that people type into forms."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated

from pydantic import AfterValidator


def _in_utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


#: A time sent without a zone is Ghana's, which is UTC. Left without one it can't
#: be compared with a time that has one, and the request fails.
UtcDatetime = Annotated[datetime, AfterValidator(_in_utc)]
