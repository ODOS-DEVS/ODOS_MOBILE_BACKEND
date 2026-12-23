from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.controllers.delivery_controller import get_delivery_quote
from app.core.database import get_db
from app.schemas.delivery import DeliveryQuoteRead, DeliveryQuoteRequest

router = APIRouter(prefix="/delivery", tags=["delivery"])


@router.post("/quote", response_model=DeliveryQuoteRead)
def delivery_quote(payload: DeliveryQuoteRequest, db: Session = Depends(get_db)):
    return get_delivery_quote(payload, db)


@router.get("/features")
def get_delivery_features() -> dict:
    """Public delivery feature switches, so clients mirror the server (A5-R9, D16).

    `courier_dispatch_enabled`: whether vendors may ask ODOS to deliver an
    order ("Request an ODOS rider"). Off until the courier product exists.
    """
    from app.core.config import settings

    return {"courier_dispatch_enabled": bool(settings.courier_dispatch_enabled)}
