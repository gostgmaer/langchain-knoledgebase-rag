# Router health
from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from packages.api.dependencies import get_db_session
from packages.api.responses import ApiResponse
from packages.config.loader import settings

router = APIRouter(
    prefix="/health",
    tags=["Health"],
)


@router.get("")
async def health(
    request: Request,
    db: AsyncSession = Depends(get_db_session),
):
    """
    Basic application health check with DB and Redis status.
    """
    db_status = "healthy"
    try:
        await db.execute(text("SELECT 1"))
    except Exception:
        db_status = "unhealthy"

    redis_status = "healthy"
    try:
        # Closed on failure too: this runs every few seconds, exactly while Redis is down.
        async with Redis.from_url(str(settings.redis.url), encoding="utf-8", decode_responses=True) as redis_client:
            await redis_client.ping()
    except Exception:
        redis_status = "unhealthy"

    return ApiResponse(
        message="Health check successful.",
        data={
            "service": "EasyDev AI Platform",
            "version": "1.0.0",
            "status": (
                "healthy"
                if db_status == "healthy" and redis_status == "healthy"
                else "degraded"
            ),
            "database": db_status,
            "redis": redis_status,
        },
    )
