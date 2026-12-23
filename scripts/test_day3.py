import json, urllib.error, urllib.request

BASE = "http://127.0.0.1:8000"

def req(method, path, body=None, token=None):
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    r = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(r) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())

# 1. Create 3 riders and 1 restaurant near Hyderabad center
s, actors = req("POST", "/api/eval/actors", {
    "riders": 3, "restaurants": 1, "customers": 0, "near": {"lat": 17.3850, "lng": 78.4867}
})
r0, r1, r2 = actors["riders"]
rest_tok = actors["restaurants"][0]["token"]

# 2. Ping locations at different distances (r2 closest, r0 middle, r1 farthest)
print("2a. r0 ping:", req("POST", f"/api/riders/{r0['id']}/location", {"lat": 17.3920, "lng": 78.4867}, r0["token"]))
print("2b. r1 ping:", req("POST", f"/api/riders/{r1['id']}/location", {"lat": 17.4100, "lng": 78.4867}, r1["token"]))
print("2c. r2 ping:", req("POST", f"/api/riders/{r2['id']}/location", {"lat": 17.3860, "lng": 78.4867}, r2["token"]))

# 3. Ownership check: r0 trying to update r1 must fail with 403
print("3. Spoof check (expect 403):", req("POST", f"/api/riders/{r1['id']}/location", {"lat": 17.385, "lng": 78.4867}, r0["token"]))

# 4. Nearby query sorted nearest-first (expect r2, r0, r1)
s, nearby = req("GET", "/api/riders/nearby?lat=17.3850&lng=78.4867&radius_km=5", token=rest_tok)
print("4. Nearby sorted:", s, nearby)
expected_order = [r2["id"], r0["id"], r1["id"]]
actual_order = [x["rider_id"] for x in nearby["riders"] if x["rider_id"] in expected_order]
print("   Order matches [r2, r0, r1]:", actual_order == expected_order)