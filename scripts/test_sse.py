import hashlib, hmac, json, threading, time, urllib.request

BASE = "http://127.0.0.1:8000"
SECRET = "whsec_aiopen_r2_test"

def req(method, path, body=None, token=None, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    h = {"Content-Type": "application/json", **(headers or {})}
    if token:
        h["Authorization"] = f"Bearer {token}"
    with urllib.request.urlopen(urllib.request.Request(BASE + path, data=data, headers=h, method=method)) as r:
        return json.loads(r.read())

actors = req("POST", "/api/eval/actors", {"riders": 1, "restaurants": 1, "customers": 1, "near": {"lat": 17.385, "lng": 78.4867}, "rider_capacity": 2})
rider, rest, cust = actors["riders"][0], actors["restaurants"][0], actors["customers"][0]
req("POST", f"/api/riders/{rider['id']}/location", {"lat": 17.386, "lng": 78.4867}, rider["token"])

o = req("POST", "/api/orders", {"restaurant_id": rest["id"], "items": [{"name": "Pasta", "quantity": 1, "price": 300}], "dropoff_lat": 17.405, "dropoff_lng": 78.500}, cust["token"], {"Idempotency-Key": f"sse_{time.time_ns()}"})
evt = json.dumps({"id": f"evt_{time.time_ns()}", "type": "payment.succeeded", "data": {"order_id": o["id"], "amount": 300}}).encode()
ts = int(time.time())
sig = hmac.new(SECRET.encode(), f"{ts}.".encode() + evt, hashlib.sha256).hexdigest()
urllib.request.urlopen(urllib.request.Request(BASE + "/api/payments/webhook", data=evt, headers={"Content-Type": "application/json", "X-Signature": f"t={ts},v1={sig}"}, method="POST")).read()

req("POST", f"/api/orders/{o['id']}/status", {"status": "ACCEPTED"}, rest["token"])
req("POST", f"/api/orders/{o['id']}/status", {"status": "READY"}, rest["token"])
time.sleep(1.2)
offers = req("GET", f"/api/riders/{rider['id']}/offers", token=rider["token"])["offers"]
req("POST", f"/api/riders/{rider['id']}/offers/{offers[0]['offer_id']}/accept", None, rider["token"])

def listen():
    r = urllib.request.Request(f"{BASE}/api/orders/{o['id']}/track", headers={"Authorization": f"Bearer {cust['token']}"})
    with urllib.request.urlopen(r, timeout=10) as resp:
        for _ in range(18):
            line = resp.readline().decode().strip()
            if line and not line.startswith(":"):
                print("[SSE]", line)
            if "DELIVERED" in line:
                break

t = threading.Thread(target=listen)
t.start()
time.sleep(0.5)
req("POST", f"/api/riders/{rider['id']}/location", {"lat": 17.392, "lng": 78.490}, rider["token"])
time.sleep(0.3)
req("POST", f"/api/orders/{o['id']}/status", {"status": "PICKED_UP"}, rider["token"])
time.sleep(0.3)
req("POST", f"/api/riders/{rider['id']}/location", {"lat": 17.400, "lng": 78.496}, rider["token"])
time.sleep(0.3)
req("POST", f"/api/orders/{o['id']}/status", {"status": "DELIVERED"}, rider["token"])
t.join()