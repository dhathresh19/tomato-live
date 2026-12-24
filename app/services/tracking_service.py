import math

AVG_CITY_SPEED_KMH = 25.0

def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r = 6371.0  # Earth radius in km
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lambda = math.radians(lng2 - lng1)
    a = (
        math.sin(d_phi / 2) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2) ** 2
    )
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))

def estimate_eta_minutes(rider_lat: float, rider_lng: float, dest_lat: float, dest_lng: float, speed_km: float = AVG_CITY_SPEED_KMH) -> tuple[float, int]:
    dist_km = haversine_km(rider_lat, rider_lng, dest_lat, dest_lng)
    minutes = max(1, math.ceil((dist_km / speed_km) * 60))
    return round(dist_km, 3), minutes
