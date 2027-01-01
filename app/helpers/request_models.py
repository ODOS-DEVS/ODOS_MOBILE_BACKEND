"""Build a request model by hand without turning its errors into 500s.

FastAPI cannot bind a Pydantic model directly from a multipart body, so routes that accept
file uploads declare every field as `Form(...)` and assemble the model themselves. Routes that
accept two body shapes (JSON or form-encoded login) do the same.

The catch is that FastAPI's automatic 422 only covers models IT binds. A `ValidationError`
raised by code inside a handler is an ordinary unhandled exception, so the client gets
`500 {"detail": "Something went wrong on our end."}` for a field they mistyped.

Both were reachable from ordinary input:
  * `POST /api/vendor/products` with `name` set to a single space returned 500, while an empty
    name correctly returned 422.
  * `POST /api/orders/{id}/returns` with a body missing required fields returned 500.

`app/routes/auth.py` already had the right answer inline -- catch `ValidationError`, re-raise
as `RequestValidationError` -- which puts the response back on the path FastAPI would have
used. This is that, in one place, so the next multipart route does not have to rediscover it.

    payload = validated(VendorProductCreate, name=name, price=price, ...)
    payload = validated_from(ReturnRequestCreate, await json_body(request))
"""

from __future__ import annotations

from typing import TypeVar

from fastapi import HTTPException, Request, status
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, ValidationError

ModelT = TypeVar("ModelT", bound=BaseModel)


async def json_body(request: Request) -> object:
    """The body as JSON, or a 422 when it is not JSON at all."""
    try:
        return await request.json()
    except (ValueError, RecursionError) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="The request body is not valid JSON.",
        ) from exc


def validated(model: type[ModelT], /, **fields) -> ModelT:
    """Construct `model`, raising a 422 rather than a 500 when the fields are wrong."""
    try:
        return model(**fields)
    except ValidationError as exc:
        raise RequestValidationError(exc.errors()) from exc


def validated_from(model: type[ModelT], data: object) -> ModelT:
    """`model_validate` for a body that arrives as one object, with the same 422 guarantee.

    Separate from `validated` because `model_validate` accepts shapes `**fields` cannot --
    notably a non-dict JSON body, which should be a 422 about the body rather than a
    TypeError about keyword arguments.
    """
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        raise RequestValidationError(exc.errors()) from exc
