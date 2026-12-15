# Microservices (`--split`), Events & Mesh (`lyn.Service`)

Offload CPU-heavy or isolated Python server functions (ML inference, PDF/video processing, billing) onto dedicated worker instances with zero code changes in your UI components.

## Annotate Heavy Server Functions with `@service`

```python
@service("billing")
def compute_invoice(order_id: int) -> dict:
    # Runs locally in monolith mode, or remotely on the `billing` service when split!
    return {"order_id": order_id, "total": 149.0}
```

## Register Remote Service Endpoints

In `bootstrap.py`:

```python
from lyn import Service, Env

Service.register(
    "billing",
    Env.get("BILLING_SERVICE_URL", "http://127.0.0.1:8081"),
    secret=Env.get("LYN_SERVICE_SECRET", "shared-hmac-secret"),
)
```

Start split workers via CLI:

```bash
# Primary web app
lynpy serve --port 8080

# Dedicated billing worker
lynpy serve --port 8081 --split=billing
```

Every cross-service call is signed with HMAC-SHA256 (`X-Lyn-Service-Sig`) and verified via `Service.verify_signature(body, sig, secret)`.

## Domain Event Bus (`lyn.Events`)

Decouple domain mutations from side effects (emails, LiveHub pushes, queue jobs):

```python
from lyn import Events, Live, Queue

@Events.on("order.paid")
def on_paid(payload):
    Live.notify("orders", payload)
    Queue.dispatch("send_receipt", payload)

Events.emit("order.paid", {"order_id": 99})
```
