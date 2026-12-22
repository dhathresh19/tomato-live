import hashlib, hmac, json, time, urllib.request, urllib.error

BASE = "http://127.0.0.1:8000"
SECRET = "whsec_aiopen_r2_test"

def req(method, path, body=None, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    h = {"Content-Type": "application/json", **(headers or {})}
    r = urllib.request.Request(BASE + path, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(r) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())

def sign(body_bytes, ts=None, secret=SECRET):
    ts = ts or int(time.time())
    sig = hmac.new(secret.encode(), f"{ts}.".encode() + body_bytes, hashlib.sha256).hexdigest()
    return f"t={ts},v1={sig}"

# 1. Create actors
s, actors = req("POST", "/api/eval/actors", {"riders": 1, "restaurants": 1, "customers": 1, "near": {"lat": 17.385, "lng": 78.4867}})
print("1. Actors:", s, actors.keys())
cust_tok = actors["customers"][0]["token"]
rest_id = actors["restaurants"][0]["id"]
rest_tok = actors["restaurants"][0]["token"]

# 2. Idempotent order creation
order_body = {"restaurant_id": rest_id, "items": [{"name": "Biryani", "quantity": 1, "price": 250}], "dropoff_lat": 17.39, "dropoff_lng": 78.49}
s1, o1 = req("POST", "/api/orders", order_body, {"Authorization": f"Bearer {cust_tok}", "Idempotency-Key": "key-1"})
s2, o2 = req("POST", "/api/orders", order_body, {"Authorization": f"Bearer {cust_tok}", "Idempotency-Key": "key-1"})
print("2. Idempotent order:", s1, s2, o1["id"] == o2["id"], "total:", o1["total"])

# 3. Try accepting BEFORE payment (must fail 409)
s, err = req("POST", f"/api/orders/{o1['id']}/status", {"status": "ACCEPTED"}, {"Authorization": f"Bearer {rest_tok}"})
print("3. Accept before pay (expect 409):", s, err)

# 4. Signed webhook (bad sig -> 401, valid -> 200, replay same event -> 200 already_processed)
evt = json.dumps({"id": "evt_test_1", "type": "payment.succeeded", "data": {"order_id": o1["id"], "amount": 250}}).encode()
for label, sig in [("bad_sig", sign(evt, secret="wrong")), ("valid", sign(evt)), ("replay", sign(evt))]:
    r = urllib.request.Request(BASE + "/api/payments/webhook", data=evt, headers={"Content-Type": "application/json", "X-Signature": sig}, method="POST")
    try:
        with urllib.request.urlopen(r) as resp:
            print(f"4. Webhook {label}:", resp.status, json.loads(resp.read()))
    except urllib.error.HTTPError as e:
        print(f"4. Webhook {label}:", e.code, json.loads(e.read()))

# 5. Accept AFTER payment (must succeed 200)
s, o_acc = req("POST", f"/api/orders/{o1['id']}/status", {"status": "ACCEPTED"}, {"Authorization": f"Bearer {rest_tok}"})
print("5. Accept after pay (expect 200):", s, o_acc["status"])