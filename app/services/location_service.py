import time
from app.core.redis import redis_client

GEO_KEY = "riders:geo"
ONLINE_TTL_SECONDS = 60
LOCATION_CACHE_TTL_SECONDS = 300

def _online_key(rider_id: str) -> str:
    return f"rider:online:{rider_id}"

def _loc_key(rider_id: str) -> str:
    return f"rider:loc:{rider_id}"

async def update_rider_location(rider_id: str, lat: float, lng: float) -> dict:
    now = time.time()
    pipe = redis_client.pipeline()
    # IMPORTANT: Redis GEO order is (longitude, latitude, member)
    pipe.geoadd(GEO_KEY, (lng, lat, rider_id))
    pipe.set(_online_key(rider_id), "1", ex=ONLINE_TTL_SECONDS)
    pipe.hset(_loc_key(rider_id), mapping={"lat": str(lat), "lng": str(lng), "ts": str(now)})
    pipe.expire(_loc_key(rider_id), LOCATION_CACHE_TTL_SECONDS)
    await pipe.execute()
    return {"rider_id": rider_id, "lat": lat, "lng": lng, "ts": now, "online":True}

async def is_rider_online(rider_id: str) -> bool:
    return bool(await redis_client.exists(_online_key(rider_id)))

async def get_rider_location(rider_id: str) -> dict | None:
    data = await redis_client.hgetall(_loc_key(rider_id))
    if not data:
        return None
    online = await is_rider_online(rider_id)
    return {
        "rider_id": rider_id,
        "lat": float(data["lat"]),
        "lng": float(data["lng"]),
        "ts": float(data["ts"]),
        "online": online,
    }

async def find_nearby_online_riders(lat: float, lng: float, radius_km: float = 5.0, limit: int = 100) -> list[dict]:
    # Returns [(rider_id, distance_km), ...] sorted nearest-first
    candidates = await redis_client.geosearch(
        name=GEO_KEY,
        longitude=lng,
        latitude=lat,
        radius=radius_km,
        unit="km",
        sort="ASC",
        count=limit,
        withdist=True,
    )
    if not candidates:
        return []

    # Check heartbeat TTLs in ONE round-trip using pipeline
    pipe = redis_client.pipeline()
    for rider_id, _ in candidates:
        pipe.exists(_online_key(rider_id))
    statuses = await pipe.execute()

    online_riders = []
    stale_ids = []
    for (rider_id, dist_km), alive in zip(candidates, statuses):
        if alive:
            online_riders.append({"rider_id": rider_id, "distance_km": round(float(dist_km), 3)})
        else:
            stale_ids.append(rider_id)

    # Lazy cleanup of expired riders from the GEO set
    if stale_ids:
        await redis_client.zrem(GEO_KEY, *stale_ids)

    return online_riders
