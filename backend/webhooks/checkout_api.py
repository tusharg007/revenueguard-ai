import logging
from fastapi import Depends
from backend.api.access import limit, require_operator
from uuid import uuid4

from fastapi import APIRouter, Body, HTTPException

from backend.config import get_settings
from backend.integrations.razorpay_client import create_order

logger = logging.getLogger(__name__)
router = APIRouter()


@router.post("/api/orders", dependencies=[Depends(require_operator), Depends(limit)])
async def create_demo_order(
    amount_paise: int = Body(..., ge=100, le=10_000_000),
    receipt: str | None = Body(default=None, max_length=40),
):
    """Create a real Razorpay test order for the Live Sandbox demo."""
    settings = get_settings()
    if not test_mode():
        raise HTTPException(503, "Test mode unavailable")
    receipt = receipt or f"demo-{uuid4().hex[:8]}"

    try:
        order = create_order(amount_paise=amount_paise, receipt=receipt)
        return {
            "order_id": order["id"],
            "amount": order["amount"],
            "currency": order["currency"],
            "key_id": settings.RAZORPAY_KEY_ID,
            "receipt": receipt,
        }
    except Exception:
        raise HTTPException(502, "Order creation failed") from None


def test_mode():
    settings = get_settings()
    return bool(settings.RAZORPAY_KEY_ID and settings.RAZORPAY_KEY_ID.startswith("rzp_test_")
                and settings.RAZORPAY_KEY_SECRET)


@router.get("/api/razorpay/status")
async def razorpay_status():
    # get_settings caches configuration. No connectivity claim or provider call.
    return {"connected": test_mode(), "environment": "Test configuration only"}
