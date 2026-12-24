import concurrent.futures, hashlib, hmac, json, time, urllib.error, urllib.request

BASE = "http://127.0.0.1:8000"
SECRET = "whsec_aiopen_r2_test"

def req(method, path, body=None, token=None, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    h = {"Content-Type": "application/json", **(headers or {})}
    if token:
        h["Authorization"] = f"Bearer {token}"
    r = urllib.request.Request(BASE + path, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(r) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())

def pay(order_id, amount=200):
    evt = json.dumps({"id": f"evt_{order_id}_{time.time_ns()}", "type": "payment.succeeded", "data": {"order_id": order_id, "amount": amount}}).encode()
    ts = int(time.time())
    sig = hmac.new(SECRET.encode(), f"{ts}.".encode() + evt, hashlib.sha256).hexdigest()
    r = urllib.request.Request(BASE + "/api/payments/webhook", data=evt, headers={"Content-Type": "application/json", "X-Signature": f"t={ts},v1={sig}"}, method="POST")
    with urllib.request.urlopen(r) as resp:
        return resp.status

def make_ready_order(rest_id, rest_tok, cust_tok, key):
    _, o = req("POST", "/api/orders", {"restaurant_id": rest_id, "items": [{"name": "Dosa", "quantity": 1, "price": 200}], "dropoff_lat": 17.39, "dropoff_lng": 78.49}, cust_tok, {"Idempotency-Key": key})
    pay(o["id"])
    req("POST", f"/api/orders/{o['id']}/status", {"status": "ACCEPTED"}, rest_tok)
    req("POST", f"/api/orders/{o['id']}/status", {"status": "READY"}, rest_tok)
    return o["id"]

# 1. Spawn 2 riders (capacity=1), 1 restaurant, 1 customer
_, actors = req("POST", "/api/eval/actors", {"riders": 2, "restaurants": 1, "customers": 1, "near": {"lat": 17.385, "lng": 78.4867}, "rider_capacity": 1})
r_near, r_far = actors["riders"]
rest_id, rest_tok = actors["restaurants"][0]["id"], actors["restaurants"][0]["token"]
cust_tok = actors["customers"][0]["token"]

req("POST", f"/api/riders/{r_near['id']}/location", {"lat": 17.3855, "lng": 78.4867}, r_near["token"])
req("POST", f"/api/riders/{r_far['id']}/location", {"lat": 17.3950, "lng": 78.4867}, r_far["token"])

# 2. Order 1 -> nearest rider MUST get the offer
o1 = make_ready_order(rest_id, rest_tok, cust_tok, f"d4_o1_{time.time_ns()}")
time.sleep(1.5)
_, offers1 = req("GET", f"/api/riders/{r_near['id']}/offers", token=r_near["token"])
print("1. Nearest rider offers:", offers1)
offer1_id = offers1["offers"][0]["offer_id"]

# 3. Race: 5 simultaneous accept requests on the same offer -> only ONE 200!
with concurrent.futures.ThreadPoolExecutor(max_workers=5) as ex:
    futs = [ex.submit(req, "POST", f"/api/riders/{r_near['id']}/offers/{offer1_id}/accept", None, r_near["token"]) for _ in range(5)]
    results = [f.result()[0] for f in futs]
print("2. Parallel accept race statuses (expect exactly one 200):", sorted(results))

# 4. Order 2 -> r_near is now at capacity (1/1), so r_far MUST get the offer!
o2 = make_ready_order(rest_id, rest_tok, cust_tok, f"d4_o2_{time.time_ns()}")
time.sleep(1.5)
_, offers2_near = req("GET", f"/api/riders/{r_near['id']}/offers", token=r_near["token"])
_, offers2_far = req("GET", f"/api/riders/{r_far['id']}/offers", token=r_far["token"])
print("3. Capacity spillover -> near:", offers2_near, "| far:", offers2_far)