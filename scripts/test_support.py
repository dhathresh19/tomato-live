import json, time, urllib.request

BASE = "http://127.0.0.1:8000"

def req(method, path, body=None, token=None, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    h = {"Content-Type": "application/json", **(headers or {})}
    if token:
        h["Authorization"] = f"Bearer {token}"
    with urllib.request.urlopen(urllib.request.Request(BASE + path, data=data, headers=h, method=method)) as r:
        return json.loads(r.read())

actors = req("POST", "/api/eval/actors", {"riders": 0, "restaurants": 1, "customers": 1, "near": {"lat": 17.385, "lng": 78.4867}})
rest, cust = actors["restaurants"][0], actors["customers"][0]
o = req("POST", "/api/orders", {"restaurant_id": rest["id"], "items": [{"name": "Idli", "quantity": 2, "price": 60}], "dropoff_lat": 17.39, "dropoff_lng": 78.49}, cust["token"], {"Idempotency-Key": f"sup_{time.time_ns()}"})

for q in ["Where is my order?", "Why is my order late?"]:
    ans = req("POST", "/api/support/ask", {"order_id": o["id"], "question": q}, cust["token"])
    print(q, "->", ans["status"], "|", ans["delay_reason"], "|", ans["answer"])
    print("   tools:", [t["tool"] for t in ans["tool_calls"]])