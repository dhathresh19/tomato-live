from app.core.redis import get_arq_redis_settings
from app.db.database import AsyncSessionLocal
from app.services.dispatch_service import expire_offer_and_retry, offer_next_rider

async def ping_job(ctx, message: str) -> str:
    print(f"[ARQ WORKER] Received job: {message}")
    return f"ok: {message}"

async def dispatch_order(ctx, order_id: str) -> str:
    async with AsyncSessionLocal() as db:
        offer = await offer_next_rider(db, order_id, ctx["redis"])
        if offer:
            print(f"[DISPATCH] Offered order {order_id} to rider {offer.rider_id}")
            return f"offered:{offer.id}"
        print(f"[DISPATCH] No offer created for {order_id} (retrying or already assigned)")
        return "deffered"

async def expire_offer(ctx, offer_id: str) -> str:
    async with AsyncSessionLocal() as db:
        await expire_offer_and_retry(db, offer_id, ctx["redis"])
        return f"checked:{offer_id}"

class WorkerSettings:
    functions = [ping_job, dispatch_order, expire_offer]
    redis_settings = get_arq_redis_settings()