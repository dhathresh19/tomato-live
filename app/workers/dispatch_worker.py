from app.core.redis import get_arq_redis_settings

async def ping_job(ctx, message: str) -> str:
    print(f"[ARQ WORKER] Received job: {message}")
    return f"ok: {message}"

class WorkerSettings:
    functions = [ping_job]
    redis_settings = get_arq_redis_settings()