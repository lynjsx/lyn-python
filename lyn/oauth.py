"""Sign-in with GitHub, Google, Discord, Microsoft or any OpenID Connect provider: OAuth 2.0 with PKCE and a signed
state cookie, standard library only.

    OAuth.provider("github", client_id=env("GITHUB_ID"), client_secret=env("GITHUB_SECRET"),
                   redirect_uri="https://app.example.com/auth/github/callback")

    OAuth.redirect("github")             # the answer that sends the visitor to GitHub
    OAuth.callback("github", request)    # an OAuthUser, in the endpoint GitHub sends them back to
"""

from __future__ import annotations

import hmac
import json
import secrets
import urllib.parse
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable

from . import _http
from .auth import Auth
from .errors import LynError, RpcError

if TYPE_CHECKING:
    from .http.request import Request
    from .http.response import Response

PRESETS: dict[str, dict[str, Any]] = {
    "github": {
        "authorize_url": "https://github.com/login/oauth/authorize",
        "token_url": "https://github.com/login/oauth/access_token",
        "user_url": "https://api.github.com/user",
        "emails_url": "https://api.github.com/user/emails",
        "scope": "read:user user:email",
    },
    "google": {
        "authorize_url": "https://accounts.google.com/o/oauth2/v2/auth",
        "token_url": "https://oauth2.googleapis.com/token",
        "user_url": "https://openidconnect.googleapis.com/v1/userinfo",
        "scope": "openid email profile",
        "params": {"prompt": "select_account"},
    },
    "discord": {
        "authorize_url": "https://discord.com/oauth2/authorize",
        "token_url": "https://discord.com/api/oauth2/token",
        "user_url": "https://discord.com/api/users/@me",
        "scope": "identify email",
    },
    "microsoft": {
        "authorize_url": "https://login.microsoftonline.com/common/oauth2/v2.0/authorize",
        "token_url": "https://login.microsoftonline.com/common/oauth2/v2.0/token",
        "user_url": "https://graph.microsoft.com/oidc/userinfo",
        "scope": "openid email profile",
    },
}


class OAuthError(RpcError):
    """A sign-in that can't go on: the provider refused it, its state doesn't match, or the exchange failed."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message, status)


@dataclass(frozen=True)
class OAuthUser:
    """The visitor's account at the provider. `email` is an address the provider says it verified, else None;
    one it didn't verify is `unverified_email`: fine to show, never to find an account by, because anybody can
    write someone else's address on their own account. Find accounts by (`provider`, `id`)."""

    provider: str
    id: str
    email: str | None
    name: str | None
    avatar: str | None
    unverified_email: str | None = None
    access_token: str = field(default="", repr=False)
    refresh_token: str | None = field(default=None, repr=False)
    raw: dict[str, Any] = field(default_factory=dict, repr=False)


def _first(raw: dict[str, Any], *keys: str) -> str | None:
    for key in keys:
        val = raw.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _account_id(raw: Any) -> str:
    """The id of the provider's profile as text: a number or a text that isn't empty, else "" (refused). Two people whose
    profile has no usable id would share one account."""
    for key in ("sub", "id"):
        val = raw.get(key) if isinstance(raw, dict) else None
        if val and (isinstance(val, int) and not isinstance(val, bool) or isinstance(val, str) and val.strip()):
            return str(val)
    return ""


class OAuth:
    Error = OAuthError
    STATE_COOKIE = "_lyn_oauth"
    STATE_TTL = 600

    # How requests are made: (method, url, headers, body) -> (status, text). A test puts its own here.
    http: Callable[[str, str, dict[str, str], "str | None"], tuple[int, str]] = staticmethod(_http.send)
    _providers: dict[str, dict[str, Any]] = {}

    @classmethod
    def provider(
        cls,
        name: str,
        *,
        client_id: str,
        client_secret: str,
        redirect_uri: str,
        scope: str | None = None,
        issuer: str | None = None,
        authorize_url: str | None = None,
        token_url: str | None = None,
        user_url: str | None = None,
        email_verified: bool = False,
        params: dict[str, str] | None = None,
    ) -> None:
        """Sets up a provider: `github`, `google`, `discord`, `microsoft`, or any other name with `issuer=` (OpenID
        Connect finds the rest) or the three URLs. `email_verified=True` is for a provider that only ever gives
        addresses it verified and doesn't say so; `params=` are added to the sign-in URL."""
        key = str(name).strip().lower()
        conf: dict[str, Any] = dict(PRESETS.get(key, {"scope": "openid email profile"}))
        given = {"authorize_url": authorize_url, "token_url": token_url, "user_url": user_url, "scope": scope}
        conf.update({k: v for k, v in given.items() if v})
        if issuer:
            conf["issuer"] = str(issuer).rstrip("/")
        elif not all(conf.get(k) for k in ("authorize_url", "token_url", "user_url")):
            raise ValueError(f"OAuth provider {key!r}: pass issuer=, or authorize_url=, token_url= and user_url=")
        if not client_id or not client_secret:
            raise ValueError(f"OAuth provider {key!r}: client_id and client_secret are needed")
        conf.update(
            client_id=str(client_id), client_secret=str(client_secret), redirect_uri=str(redirect_uri),
            email_verified=bool(email_verified), params={**conf.get("params", {}), **(params or {})},
        )
        cls._providers[key] = conf

    @classmethod
    def providers(cls) -> list[str]:
        """The names set up so far (for a list of sign-in buttons)."""
        return list(cls._providers)

    @classmethod
    def redirect(cls, name: str) -> Response:
        """The redirect to the provider's sign-in page. It also sets a signed, 10-minute cookie that ties the answer
        to this browser."""
        from .http.response import Response

        key, conf = cls._config(name)
        pkce = Auth.pkce_pair()
        state = secrets.token_urlsafe(24)
        url = Auth.oauth_authorize_url(
            endpoint=conf["authorize_url"],
            client_id=conf["client_id"],
            redirect_uri=conf["redirect_uri"],
            scope=conf["scope"],
            state=state,
            code_challenge=pkce["challenge"],
        )
        if conf["params"]:
            url += "&" + urllib.parse.urlencode(conf["params"])
        cookie = Auth.issue_token(
            {"p": key, "s": state, "v": pkce["verifier"]}, type="oauth-state", ttl=cls.STATE_TTL
        )
        res = Response.redirect(url, allow_external=True, headers={"cache-control": "no-store"})
        return res.add_cookie(cls._cookie(cookie, cls.STATE_TTL, conf))

    @classmethod
    def callback(cls, name: str, request: Request | None = None) -> OAuthUser:
        """The signed-in visitor, in the endpoint the provider sends them back to. Raises OAuth.Error when the state
        isn't the one this browser was given (a forged link), or the provider refuses."""
        req = request or Auth.current_request()
        if req is None:
            raise LynError("OAuth.callback() needs the request: OAuth.callback(name, request)")
        key, conf = cls._config(name)
        Auth.add_response_cookie(cls._cookie("", 0, conf))
        saved = Auth.verify_token(req.cookies.get(cls.STATE_COOKIE), type="oauth-state") or {}
        state = req.query.get("state", "")
        if saved.get("p") != key or not state or not hmac.compare_digest(str(saved.get("s")).encode(), state.encode()):
            raise OAuthError("This sign-in has expired or was started in another browser: start again")
        if req.query.get("error"):
            raise OAuthError("The provider refused the sign-in")
        code = req.query.get("code", "")
        if not code:
            raise OAuthError("The provider sent no authorization code")

        form = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": conf["redirect_uri"],
            "client_id": conf["client_id"],
            "client_secret": conf["client_secret"],
            "code_verifier": saved["v"],
        }
        tokens = cls._fetch(
            "POST", conf["token_url"], {"content-type": "application/x-www-form-urlencoded"}, urllib.parse.urlencode(form)
        )
        access = tokens.get("access_token") if isinstance(tokens, dict) else None
        if not isinstance(access, str) or not access:
            raise OAuthError("The provider gave no access token", 502)
        bearer = {"authorization": f"Bearer {access}"}
        raw = cls._fetch("GET", conf["user_url"], bearer)
        uid = _account_id(raw)
        if not uid:
            raise OAuthError("The provider gave no account id", 502)
        email, verified = cls._email(key, conf, raw, bearer)
        avatar = _first(raw, "avatar_url", "picture")
        if key == "discord" and raw.get("avatar"):
            avatar = f"https://cdn.discordapp.com/avatars/{uid}/{raw['avatar']}.png"
        refresh = tokens.get("refresh_token")
        return OAuthUser(
            provider=key,
            id=uid,
            email=email if verified else None,
            unverified_email=None if verified else email,
            name=_first(raw, "name", "displayName", "global_name", "preferred_username", "username", "login"),
            avatar=avatar,
            access_token=access,
            refresh_token=refresh if isinstance(refresh, str) else None,
            raw=raw,
        )

    @classmethod
    def _email(
        cls, key: str, conf: dict[str, Any], raw: dict[str, Any], bearer: dict[str, str]
    ) -> tuple[str | None, bool]:
        """The account's address, and whether the provider says it belongs to the person."""
        given = _first(raw, "email", "mail")
        if key == "github":
            # The profile's address is whatever the person made public; the list says which ones are verified.
            try:
                listed = cls._fetch("GET", conf["emails_url"], bearer)
            except OAuthError:
                listed = []
            good = [e for e in listed if isinstance(e, dict) and e.get("verified") is True and _first(e, "email")] if (
                isinstance(listed, list)
            ) else []
            pick = next((e for e in good if e.get("primary") is True), good[0] if good else None)
            return (pick["email"], True) if pick else (given, False)
        if key == "discord":
            return given, raw.get("verified") is True
        if key == "microsoft":
            # Each tenant's admins write these addresses, and any tenant can sign in: never proof of who owns one.
            return given, conf["email_verified"]
        return given, conf["email_verified"] or raw.get("email_verified") in (True, "true")

    @classmethod
    def _fetch(cls, method: str, url: str, headers: dict[str, str], body: str | None = None) -> Any:
        host = urllib.parse.urlsplit(url).netloc
        try:
            status, text = cls.http(method, url, {"accept": "application/json", "user-agent": "lyn-python", **headers}, body)
        except OSError as exc:
            raise OAuthError(f"{host} can't be reached", 502) from exc
        if not 200 <= int(status) < 300:
            raise OAuthError(f"{host} answered HTTP {status}", 502)
        try:
            return json.loads(text)
        except ValueError:
            raise OAuthError(f"{host} didn't answer with JSON", 502) from None

    @classmethod
    def _config(cls, name: str) -> tuple[str, dict[str, Any]]:
        key = str(name).strip().lower()
        conf = cls._providers.get(key)
        if conf is None:
            raise OAuthError(f"Sign-in with {key!r} isn't set up (OAuth.provider)", 404)
        if "issuer" in conf and not conf.get("discovered"):
            found = cls._fetch("GET", conf["issuer"] + "/.well-known/openid-configuration", {})
            # The document has to be about this issuer (OpenID Connect Discovery, section 4.3)
            if not isinstance(found, dict) or str(found.get("issuer", "")).rstrip("/") != conf["issuer"]:
                raise OAuthError(f"The discovery document of {key!r} names another issuer", 502)
            urls = {
                "authorize_url": found.get("authorization_endpoint"),
                "token_url": found.get("token_endpoint"),
                "user_url": found.get("userinfo_endpoint"),
            }
            conf = {**{k: v for k, v in urls.items() if v}, **conf, "discovered": True}
            if not all(conf.get(k) for k in urls):
                raise OAuthError(f"The discovery document of {key!r} lacks an endpoint", 502)
            cls._providers[key] = conf
        return key, conf

    @classmethod
    def _cookie(cls, value: str, ttl: int, conf: dict[str, Any]) -> str:
        # SameSite=Lax: the provider's redirect back is a top-level GET, which still carries it.
        secure = conf["redirect_uri"].lower().startswith("https:")
        return Auth.session_cookie(value, name=cls.STATE_COOKIE, ttl=ttl, secure=secure)

    @classmethod
    def reset(cls) -> None:
        cls._providers = {}
        cls.http = staticmethod(_http.send)
