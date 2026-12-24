from fastapi import FastAPI
from contextlib import asynccontextmanager
from sqlalchemy import text

from app.core.exceptions import register_exception_handlers
from app.core.redis import close_arq_pool, init_arq_pool, redis_client
from app.db.database import AsyncSessionLocal, engine, Base

from app.api.routes.auth import router as auth_router
from app.api.routes.orders import router as orders_router
from app.api.routes.payments import router as payments_router
from app.api.routes.eval import router as eval_router
from app.api.routes.riders import router as rider_router
from app.api.routes.support import router as support_router

import app.models.user
import app.models.core


@asynccontextmanager
async def lifespan(_: FastAPI):
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    await init_arq_pool()
    yield
    await close_arq_pool()
    await redis_client.close()
    await engine.dispose()


app = FastAPI(
    title="Tomato Live API",
    description="Order dispatch and live tracking backend",
    version="1.0.0",
    lifespan=lifespan,
)

@app.get("/")
async def root():
    return {"message": "Tomato Live API is running"}

@app.get("/health")
async def health():
    async with AsyncSessionLocal() as session:
        await session.execute(text("SELECT 1"))
    pong = await redis_client.ping()
    return {"status": "healthy", "postgres": "ok", "redis": "ok" if pong else "error"}

register_exception_handlers(app=app)
app.include_router(auth_router)
app.include_router(orders_router)
app.include_router(payments_router)
app.include_router(eval_router)
app.include_router(rider_router)
app.include_router(support_router)
