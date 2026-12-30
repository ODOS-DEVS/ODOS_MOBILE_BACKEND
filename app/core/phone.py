"""Ghana mobile number helpers (local 10-digit format)."""

from fastapi import HTTPException, status


def extract_phone_digits(value: str) -> str:
    return "".join(character for character in value if character in "0123456789")


def normalize_ghana_phone(value: str) -> str:
    digits = extract_phone_digits(value)

    if len(digits) == 10 and digits.startswith("0"):
        return digits

    if len(digits) == 12 and digits.startswith("233"):
        return f"0{digits[3:]}"

    # Written "+233 (0) 24 123 4567".
    if len(digits) == 13 and digits.startswith("2330"):
        return digits[3:]

    if len(digits) == 9:
        return f"0{digits}"

    raise HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        detail="Phone number must be 10 digits (e.g. 0541234567).",
    )


def normalize_ghana_mobile(value: str) -> str:
    """A number that can receive a text: every Ghana mobile starts 02 or 05."""
    local = normalize_ghana_phone(value)
    if local[:2] not in ("02", "05"):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Enter a Ghana mobile number, such as 024 123 4567.",
        )
    return local


def is_valid_ghana_phone(value: str) -> bool:
    try:
        normalize_ghana_phone(value)
    except HTTPException:
        return False
    return True


def to_international_ghana_phone(value: str) -> str:
    """Arkesel-style international number: 233XXXXXXXXX (digits only, no +)."""
    local = normalize_ghana_phone(value)
    return f"233{local[1:]}"
