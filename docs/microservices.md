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

In `app/bootstrap.py`:

```python
from lyn import Service, Env

Service.register(
    "billing",
    Env.get("BILLING_SERVICE_URL", "http://127.0.0.1:8081"),
    secret=Env.require("LYN_SERVICE_SECRET"),  # never a fallback: anyone who knows it can call the node
)
```

Set the same `LYN_SERVICE_SECRET` on every node (or call `Service.set_secret(...)` on the receiving one).

```bash
lynpy serve --split                  # the app, and a process for each service in it
lynpy serve --split --replicas=2     # two for each
lynpy split:plan                     # the services, and their functions
```

```bash
# Each on a machine of its own
lynpy serve --port 8080
lynpy serve --port 8081 --split=billing
```

`--split` leaves out the services that `app/bootstrap.py` registers an address for, makes a secret for the run when there is
none, and starts a service again when it stops.

## Several nodes of a service

```python
from lyn import Service

Service.register("billing", ["http://10.0.0.5:8081", "http://10.0.0.6:8081"], timeout=10)
```

Calls take turns. A node that can't be reached is passed over; a call that was sent is never sent again.

## Calling a service from your own code

```python
from lyn import Service

try:
    invoice = Service.call("billing", "compute_invoice", {"order_id": 7})
except Service.Error as ex:
    print(ex.status, ex, ex.data)
```

Errors a function raises for its caller (`RpcError`, `validate()`) reach the visitor as if it had run in the app. When no
node answers, the visitor gets a 503: `The billing service is not available`.

### How mesh calls are secured

- The calling node checks `@auth`, `@rate_limit` and the RPC guard as usual, then sends the function, its
  arguments, the calling user, a timestamp and a nonce, signed with HMAC-SHA256 (`X-Lyn-Service-Sig`) over the
  method, the RPC path and the body (`POST /_lyn/rpc\n` + body), so a signature is good for that call only.
- The service node checks the signature, refuses calls more than 60 seconds old or whose nonce it has already
  seen (replays; in all processes of the node when they share a `Cache` store), and runs the function as the forwarded user, so `@auth("ability")` works on the node too.
  A user that isn't a dict is forwarded as `user.to_dict()`, or `{"id": user.id}`, and passwords, tokens and secrets
  in it stay behind.
- A signed call reaches every `@service("billing")` function, also one that no page calls. A browser gets a 404 for those.
- On a node started with `--split=billing`, the `@service("billing")` functions refuse direct calls from
  browsers (403): only signed mesh calls reach them. Without `LYN_SERVICE_SECRET` the node accepts no mesh
  calls (503), and `Service.call` refuses to send unsigned ones. In production the secret must be at least 32 bytes.
- Still keep service nodes on a private network: the signature proves who called, but the node is an RPC server.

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
