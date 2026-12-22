import asyncio
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse

from maxx import budget
from maxx.auth import ratelimit
from maxx.auth.deps import OptionalUser, client_ip, same_origin
from maxx.config import settings
from maxx.flow import run_scan
from maxx.providers import BudgetExceeded, ProviderError
from maxx.scan import Item, ScanError, ScanResult, max_upload, validate_image

router = APIRouter(dependencies=[Depends(same_origin)])


@router.post(
    "/scan",
    response_model=ScanResult,
    responses={code: {"model": ScanError} for code in (413, 422, 503)},
)
async def scan(
    request: Request,
    user: OptionalUser,
    owns_similar: bool = False,
    title: Annotated[str | None, Query(max_length=300)] = None,
    price: str | None = None,
    merchant: str | None = None,
):
    request_id = str(uuid.uuid4())
    # Scans spend provider credits, so each person (or anonymous address) has an hourly allowance.
    if user:
        ratelimit.hit(f"scan:user:{user.id}", settings.scan_rate_user_per_hour, 3600)
    else:
        ratelimit.hit(f"scan:ip:{client_ip(request)}", settings.scan_rate_anonymous_per_hour, 3600)
    try:
        data = bytearray()
        async for chunk in request.stream():
            data.extend(chunk)
            if len(data) > max_upload():
                return JSONResponse(
                    {
                        "code": "upload_too_large",
                        "message": f"Choose an image up to {settings.scan_max_upload_mb} MB.",
                        "request_id": request_id,
                    },
                    status_code=413,
                )
        mime = request.headers.get("content-type", "").split(";")[0]
        validate_image(bytes(data), mime)
        corrections = {}
        if title is not None:
            if not title.strip():
                raise ValueError("Enter a product title.")
            corrections["title"] = title.strip()
        if price is not None:
            corrections["price"] = Item(price=price).price
            corrections["currency"] = "USD"
        if merchant is not None:
            corrections["merchant"] = merchant[:120]
        payer = budget.payer_for(user, client_ip(request))
        async with asyncio.timeout(100):
            with budget.payer_scope(payer, settings.ai_max_calls_per_scan):
                result = await run_scan(bytes(data), mime, owns_similar, request_id, corrections)
        from maxx.money import checkout

        current = result.item.price if result.item.currency == "USD" else None
        result.offers_seal = checkout.seal_offers(result.rows, current)
        return result
    except ValueError:
        return JSONResponse(
            {
                "code": "invalid_upload",
                "message": (
                    "Check the image type, size and product details. Use PNG, JPG or WebP"
                    f" up to {settings.scan_max_upload_mb} MB and 16 megapixels."
                ),
                "request_id": request_id,
            },
            status_code=422,
        )
    except BudgetExceeded as exc:
        return JSONResponse(
            {"code": "ai_paused", "message": str(exc), "request_id": request_id},
            status_code=503,
        )
    except (ProviderError, TimeoutError) as exc:
        message = str(exc) if isinstance(exc, ProviderError) else "Scan timed out. Try again."
        return JSONResponse(
            {"code": "scan_unavailable", "message": message, "request_id": request_id},
            status_code=503,
        )
