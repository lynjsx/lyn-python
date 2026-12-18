"""Named middleware for pages, layouts, endpoints and server functions, and for the whole app from lyn.json.

    # bootstrap.py
    @Middleware.define("verified")
    def verified(req, next_fn):
        if not (req.user and req.user.get("verified")):
            return Response.redirect("/verify")
        return next_fn(req)

    # a .lynpy file
    @middleware("verified")
    def Billing():
        ...

A middleware returns next_fn(req) (what the page, endpoint or function gives) or an answer of its own: a Response, or a
raised RpcError.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Callable, Iterable

from .errors import LynError, RpcError

if TYPE_CHECKING:
    from .http.request import Request

Handler = Callable[["Request", Callable[["Request"], Any]], Any]


class Middleware:
    _registry: dict[str, Handler] = {}

    @classmethod
    def define(cls, name: str, handler: Handler | None = None) -> Any:
        """`Middleware.define("verified", handler)`, or as a decorator of the handler."""
        if handler is None:
            return lambda fn: cls.define(name, fn)
        if not callable(handler):
            raise ValueError(f"Middleware {name!r} must be callable: handler(req, next_fn)")
        cls._registry[str(name)] = handler
        return handler

    @classmethod
    def resolve(cls, item: str | Handler) -> Handler:
        if callable(item):
            return item
        if item not in cls._registry:
            # Never skipped: it may be what keeps visitors out
            raise LynError(f"Unknown middleware {item!r}: define it in the bootstrap file with Middleware.define({item!r})")
        return cls._registry[item]

    @classmethod
    def run(cls, items: Iterable[str | Handler], req: Request, final: Callable[[Request], Any]) -> Any:
        """Runs the middleware around `final`, the first one outermost."""
        chain = final
        for item in reversed(list(items)):
            chain = (lambda handler, inner: lambda r: handler(r, inner))(cls.resolve(item), chain)
        return chain(req)

    @classmethod
    def run_call(cls, items: Iterable[str | Handler], req: Any, final: Callable[[Any], Any]) -> Any:
        """run() around a server function: a Response a middleware answers with refuses the call with its status."""
        from .http.response import Response

        result = cls.run(items, req, final)
        if isinstance(result, Response):
            kind = result.headers.get("content-type", "")
            text = result.body_string.strip() if kind.startswith("text/plain") else ""
            raise RpcError(text[:300] or "Refused", result.status if result.status >= 400 else 403)
        return result

    @classmethod
    def reset(cls) -> None:
        cls._registry = {}


def middleware(*items: str | Handler) -> Callable[[Any], Any]:
    """Decorator of a page, a Layout, an endpoint or a server function: runs the named middleware (or the functions given)
    around it, left to right. `@auth`, `@permission` and `@rate_limit` are checked after them."""
    if not items:
        raise LynError('@middleware needs a name: @middleware("verified")')

    def decorator(fn: Any) -> Any:
        fn._lyn_middleware = (*items, *getattr(fn, "_lyn_middleware", ()))
        return fn

    return decorator


def middleware_of(fn: Any) -> tuple[Any, ...]:
    return tuple(getattr(fn, "_lyn_middleware", ()))


def user_after(req: Any, before: Any) -> Any:
    """The user once the middleware ran: one of them may have set `req.user`, or called Auth.login() or logout()."""
    from .auth import Auth

    if req is not None and req.user is not before:
        Auth.login(req.user)
    return Auth.user()
