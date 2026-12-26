from urllib.parse import urlparse
import redis.asyncio as redis
from arq.connections import ArqRedis, RedisSettings, create_pool
from app.core.config import settings

redis_client = redis.from_url(settings.redis_url, decode_responses=True)
arq_pool: ArqRedis | None = None

def get_arq_redis_settings() -> RedisSettings:
    # parsed = urlparse(settings.redis_url)
    # return RedisSettings(
    #     host=parsed.hostname or "redis",
    #     port=parsed.port or 6379,
    #     database=int((parsed.path or "/0").lstrip("/") or 0),
    # )
    return RedisSettings.from_dsn(settings.redis_url)

async def init_arq_pool() -> ArqRedis:
    global arq_pool
    if arq_pool is None:
        arq_pool = await create_pool(get_arq_redis_settings())
    return arq_pool

async def close_arq_pool() -> None:
    global arq_pool
    if arq_pool is not None:
        await arq_pool.aclose()
        arq_pool = None