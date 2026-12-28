"""Money written into server text: notifications, refusals, notices (D20).

One format everywhere: "GH₵1,500.50" -- cedi sign, thousands separators, two
decimal places. Server text said "GHS 169.00", and clients had to rewrite it.
SMS keeps "GHS" (sms_service): the cedi sign forces UCS-2 and halves the
message length.
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal


def cedis(amount) -> str:
    value = Decimal(str(amount if amount is not None else 0)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    sign = "-" if value < 0 else ""
    return f"{sign}GH₵{abs(value):,.2f}"
