"""Zero-dependency Mailer supporting .lynpy component HTML emails, ArrayDriver (tests),
LogDriver (dev), and stdlib smtplib SmtpDriver (with STARTTLS / SSL / AUTH).
"""

from __future__ import annotations

import base64
import contextlib
import ipaddress
import json
import logging
import re
import smtplib
import ssl
import sys
import time
from dataclasses import asdict, dataclass, field
from email.message import EmailMessage
from email.utils import formataddr, parseaddr
from typing import Any, TextIO
from urllib.parse import quote, urlencode

from . import _http, _masking
from .activity_store import ActivityStore
from .env import Env
from .queue import JobContext, Queue, builtin_job

log = logging.getLogger("lyn.mail")


def _is_loopback(host: str) -> bool:
    if str(host).lower() in ("localhost", "localhost.localdomain"):
        return True
    try:
        return ipaddress.ip_address(str(host).strip("[]")).is_loopback
    except ValueError:
        return False


# One address, alone or after a name: `a@b.c`, `Ann <a@b.c>`, `"Doe, Ann" <a@b.c>`.
_ADDR = r"[^\s,;:<>()\[\]\"\\@]+@(?:[^\s,;:<>()\[\]\"\\@]+|\[[0-9A-Za-z:.]+\])"
_ONE_ADDRESS_RE = re.compile(rf'{_ADDR}|(?:"(?:[^"\\\r\n]|\\[^\r\n])*" *|[^",;:<>()@\\\r\n]*)<{_ADDR}>')


_IN_A_LIST_RE = re.compile(r'(?:"(?:[^"\\]|\\.)*"|[^",])+')


def _addresses(value: Any) -> list[str]:
    """The addresses of a header such as `Cc: "Doe, Ann" <a@b.c>, d@e.f`."""
    return [_one_address(item) for item in _IN_A_LIST_RE.findall(str(value)) if item.strip()]


def _one_address(value: Any) -> str:
    """`value`, or ValueError when it isn't exactly one address: "a@x, b@y" from a form would reach both."""
    text = str(value).strip()
    if not _ONE_ADDRESS_RE.fullmatch(text):
        raise ValueError(f"Expected one email address, got {value!r} (pass a list for several recipients)")
    return text


@dataclass
class Message:
    to: str | list[str]
    from_addr: str
    subject: str
    html: str | None = None
    text: str | None = None
    headers: dict[str, str] = field(default_factory=dict)

    # (not a field) The headers of the message a driver built from this one, for Studio's list: made again, they would be others
    handed_over = None
    # (not a field either) What the mail server said about each recipient it didn't take, while it took the others
    refused = None


class ArrayDriver:
    def __init__(self) -> None:
        self.sent: list[Message] = []

    def deliver(self, msg: Message) -> bool:
        self.sent.append(msg)
        return True

    def clear(self) -> None:
        self.sent.clear()


_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")


class LogDriver:
    def __init__(self, io: TextIO | None = None) -> None:
        self._io = io or sys.stdout

    def deliver(self, msg: Message) -> bool:
        line = f"[Lyn.Mail] To: {msg.to} | From: {msg.from_addr} | Subject: {msg.subject}"
        # A line break (or a terminal escape) in a subject must not write a log line of its own.
        self._io.write(_CONTROL_RE.sub(lambda m: ascii(m.group(0))[1:-1], line) + "\n")
        self._io.flush()
        return True


class SmtpDriver:
    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 1025,
        username: str | None = None,
        password: str | None = None,
        use_tls: bool = False,
        use_ssl: bool = False,
        timeout: float = 10.0,
        ssl_context: ssl.SSLContext | None = None,
        allow_plaintext_auth: bool = False,
    ) -> None:
        self._host = host
        self._port = int(port)
        self._username = username
        self._password = password
        self._use_tls = use_tls
        self._use_ssl = use_ssl
        self._timeout = float(timeout)
        # Verifies the server's certificate and host name (smtplib's own default verifies nothing).
        self._ssl_context = ssl_context or ssl.create_default_context()
        self._allow_plaintext_auth = bool(allow_plaintext_auth)

    def deliver(self, msg: Message) -> bool:
        em = EmailMessage()
        em["From"] = msg.from_addr
        em["To"] = ", ".join(msg.to) if isinstance(msg.to, list) else str(msg.to)
        em["Subject"] = msg.subject
        for k, v in msg.headers.items():
            em[k] = v

        if msg.html and msg.text:
            em.set_content(msg.text)
            em.add_alternative(msg.html, subtype="html")
        elif msg.html:
            em.set_content(msg.html, subtype="html")
        else:
            em.set_content(msg.text or "")
        msg.handed_over = [(k, str(v)) for k, v in em.items()]

        wants_auth = bool(self._username and self._password)
        encrypted = self._use_ssl or self._use_tls
        if wants_auth and not encrypted and not self._allow_plaintext_auth and not _is_loopback(self._host):
            raise RuntimeError(
                f"Refusing to send SMTP credentials to {self._host} without TLS: set use_tls=True or use_ssl=True"
            )

        if self._use_ssl:
            smtp: smtplib.SMTP = smtplib.SMTP_SSL(self._host, self._port, timeout=self._timeout, context=self._ssl_context)
        else:
            smtp = smtplib.SMTP(self._host, self._port, timeout=self._timeout)
        try:
            if self._use_tls and not self._use_ssl:
                # Raises SMTPNotSupportedError if the server doesn't offer STARTTLS: never falls back to plain text.
                smtp.starttls(context=self._ssl_context)
            if wants_auth:
                smtp.login(self._username, self._password)
            refused = smtp.send_message(em)
        finally:
            # What the server says to the goodbye changes nothing: a message it took would be sent again
            with contextlib.suppress(smtplib.SMTPException, OSError):
                smtp.quit()
            smtp.close()
        # (when it takes none of them, send_message() raises)
        msg.refused = {
            str(address): f"{code} {text.decode('utf-8', 'replace') if isinstance(text, bytes) else text}"
            for address, (code, text) in (refused or {}).items()
        } or None
        if msg.refused:
            log.warning("The mail server refused %d of the recipients of a mail; the others get it: %s", len(msg.refused), _masking.message(_said(msg.refused)))
        return True


def _said(refused: dict[str, str]) -> str:
    return "refused " + ", ".join(f"{address} ({text})" for address, text in refused.items())


class HttpApiDriver:
    """Resend, Postmark or Mailgun over their HTTP APIs:

    Mail.use(Mail.HttpApiDriver(provider="resend", api_key=Env.require("RESEND_API_KEY")))
    Mail.use(Mail.HttpApiDriver(provider="mailgun", api_key=key, domain="mg.example.com"))
    """

    ENDPOINTS = {
        "resend": "https://api.resend.com/emails",
        "postmark": "https://api.postmarkapp.com/email",
        "mailgun": "https://api.mailgun.net/v3/{domain}/messages",
    }

    def __init__(
        self, *, provider: str, api_key: str, domain: str | None = None, endpoint: str | None = None, timeout: float = 15.0
    ) -> None:
        self.provider = str(provider).lower()
        if self.provider not in self.ENDPOINTS:
            raise ValueError(f"Unknown mail provider {provider!r}: {', '.join(self.ENDPOINTS)}")
        if not api_key:
            raise ValueError("api_key is empty")
        if self.provider == "mailgun" and not domain and not endpoint:
            raise ValueError("Mailgun needs domain=")
        self._api_key = str(api_key)
        self._url = endpoint or self.ENDPOINTS[self.provider].format(domain=quote(str(domain or ""), safe=""))
        self._timeout = float(timeout)

    def deliver(self, msg: Message) -> bool:
        headers, body = self.request_for(msg)
        try:
            status, answer = _http.send("POST", self._url, headers, body, timeout=self._timeout)
        except OSError as exc:
            raise RuntimeError(f"{self.provider} can't be reached: {exc}") from exc
        if not 200 <= status < 300:
            raise RuntimeError(f"{self.provider} refused the message (HTTP {status}): {answer[:200]}")
        return True

    def request_for(self, msg: Message) -> tuple[dict[str, str], str]:
        """The headers and the body of the request that sends `msg`. The recipients and the address for answers among
        the message's headers go where each service has them: as plain headers they would do nothing."""
        to = list(msg.to) if isinstance(msg.to, (list, tuple)) else [msg.to]
        given = {str(k).lower(): v for k, v in msg.headers.items()}
        cc, bcc, reply_to = (_addresses(given.get(name) or "") for name in _OWN_FIELDS)
        others = {k: str(v) for k, v in msg.headers.items() if str(k).lower() not in _OWN_FIELDS}
        if self.provider == "mailgun":
            form = [("from", msg.from_addr), *(("to", a) for a in to), *(("cc", a) for a in cc), *(("bcc", a) for a in bcc)]
            form += [("subject", msg.subject)]
            form += [(k, v) for k, v in (("html", msg.html), ("text", msg.text)) if v is not None]
            form += [("h:Reply-To", ", ".join(reply_to))] if reply_to else []
            form += [(f"h:{k}", v) for k, v in others.items()]
            auth = base64.b64encode(f"api:{self._api_key}".encode("utf-8")).decode("ascii")
            return {"authorization": f"Basic {auth}", "content-type": "application/x-www-form-urlencoded"}, urlencode(form)
        if self.provider == "postmark":
            data: dict[str, Any] = {
                "From": msg.from_addr,
                "To": ", ".join(to),
                "Cc": ", ".join(cc) or None,
                "Bcc": ", ".join(bcc) or None,
                "ReplyTo": ", ".join(reply_to) or None,
                "Subject": msg.subject,
                "HtmlBody": msg.html,
                "TextBody": msg.text,
                "Headers": [{"Name": k, "Value": v} for k, v in others.items()] or None,
            }
            headers = {"x-postmark-server-token": self._api_key, "accept": "application/json"}
        else:
            data = {
                "from": msg.from_addr,
                "to": to,
                "cc": cc or None,
                "bcc": bcc or None,
                "reply_to": reply_to or None,
                "subject": msg.subject,
                "html": msg.html,
                "text": msg.text,
                "headers": others or None,
            }
            headers = {"authorization": f"Bearer {self._api_key}"}
        body = json.dumps({k: v for k, v in data.items() if v is not None})
        return {**headers, "content-type": "application/json"}, body


_OWN_FIELDS = ("cc", "bcc", "reply-to")

QUEUE_JOB = "lyn:mail"


class Mail:
    Message = Message
    ArrayDriver = ArrayDriver
    LogDriver = LogDriver
    SmtpDriver = SmtpDriver
    HttpApiDriver = HttpApiDriver

    default_from: str | None = None
    _driver: Any = None
    _faked = False

    @staticmethod
    def address(name: str | None, email: str) -> str:
        """`"Name" <email>` with the name quoted, so a user-supplied name can't add recipients."""
        clean_email = str(email).strip()
        if any(c in clean_email for c in ",;<>\r\n\"") or clean_email.count("@") != 1:
            raise ValueError(f"Invalid email address {email!r}")
        return formataddr((str(name or "").replace("\r", " ").replace("\n", " "), clean_email))

    @classmethod
    def driver(cls) -> Any:
        """The driver set with Mail.use(). Without one, development keeps the messages in memory (Mail.driver().sent),
        and production raises: mail that goes nowhere must not look sent."""
        if cls._driver is None:
            if Env.is_production():
                raise RuntimeError("No mail driver: call Mail.use(Mail.SmtpDriver(...)) in the bootstrap file")
            cls._driver = ArrayDriver()
        return cls._driver

    @classmethod
    def use(cls, drv: Any) -> None:
        cls._driver = drv
        cls._faked = False

    @classmethod
    def fake(cls) -> ArrayDriver:
        drv = ArrayDriver()
        cls._driver = drv
        cls._faked = True
        return drv

    @classmethod
    def deliver(
        cls,
        *,
        to: str | list[str],
        subject: str,
        html: str | None = None,
        text: str | None = None,
        from_addr: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> Message:
        msg = cls._message(to=to, subject=subject, html=html, text=text, from_addr=from_addr, headers=headers)
        drv = cls.driver()
        kept = None if cls._faked else ActivityStore.keeping()  # Studio's list, in development
        if kept is None:
            drv.deliver(msg)
            return msg
        at = time.time()
        try:
            answer = drv.deliver(msg)
        except Exception as exc:
            kept.add_mail(msg, cls._transport(drv), "failed", at, exc)
            raise
        if answer is False:
            kept.add_mail(msg, cls._transport(drv), "failed", at, "")
        else:
            kept.add_mail(msg, cls._transport(drv), "logged" if isinstance(drv, (ArrayDriver, LogDriver)) else "sent", at, _said(msg.refused) if msg.refused else None)
        return msg

    @staticmethod
    def _transport(drv: Any) -> str:
        """What a driver is called in Studio: never its host, user or key."""
        if type(drv) is HttpApiDriver:
            return drv.provider
        return {ArrayDriver: "memory", LogDriver: "log", SmtpDriver: "smtp"}.get(type(drv), type(drv).__name__)

    @classmethod
    def queue(
        cls,
        *,
        to: str | list[str],
        subject: str,
        html: str | None = None,
        text: str | None = None,
        from_addr: str | None = None,
        headers: dict[str, str] | None = None,
        delay: float = 0.0,
    ) -> str:
        """Sends the message from a background job instead of now; returns the job's id. A wrong address still raises
        here, and a message the mail server refuses is tried again, as any job is."""
        msg = cls._message(to=to, subject=subject, html=html, text=text, from_addr=from_addr, headers=headers)
        return Queue.dispatch(QUEUE_JOB, asdict(msg), delay=delay)

    @staticmethod
    def _message(
        *, to: Any, subject: str, html: str | None, text: str | None, from_addr: str | None, headers: dict[str, str] | None
    ) -> Message:
        for value in (subject, *(headers or {}), *(headers or {}).values()):
            if re.search(r"[\r\n\x00]", str(value)):
                raise ValueError("A mail subject or header holds a line break or NUL")
        recipients = [_one_address(a) for a in to] if isinstance(to, (list, tuple)) else _one_address(to)
        others: dict[str, str] = {}
        for name, value in (headers or {}).items():
            if str(name).lower() in ("from", "subject"):
                raise ValueError(f"A mail's {name} isn't one of its headers=: pass {'from_addr' if str(name).lower() == 'from' else 'subject'}=")
            if str(name).lower() == "to":  # more recipients
                recipients = [*(recipients if isinstance(recipients, list) else [recipients]), *_addresses(value)]
            else:
                others[name] = value
        return Message(
            to=recipients,
            from_addr=_one_address(from_addr or Mail.default_from or "noreply@localhost"),
            subject=str(subject),
            html=None if html is None else str(html),
            text=text,
            headers=others,
        )

    @classmethod
    def sent(cls, *, to: str | None = None, subject: str | None = None) -> list[Message]:
        """The messages kept in memory (Mail.fake(), or development without a driver): all, or those to an address,
        or with a text in the subject."""

        def matches(msg: Message) -> bool:
            addresses = [parseaddr(a)[1].lower() for a in ([msg.to] if isinstance(msg.to, str) else msg.to)]
            return (to is None or parseaddr(to)[1].lower() in addresses) and (subject is None or subject in msg.subject)

        return [m for m in getattr(cls.driver(), "sent", []) if matches(m)]

    @classmethod
    def assert_sent(cls, *, to: str | None = None, subject: str | None = None, count: int | None = None) -> list[Message]:
        """Raises AssertionError unless such a message was sent (`count` of them, when given). Returns them."""
        found = cls.sent(to=to, subject=subject)
        if (not found) if count is None else len(found) != count:
            what = f"{'a' if count is None else count} mail" + (f" to {to}" if to else "")
            what += f" with {subject!r} in the subject" if subject else ""
            raise AssertionError(f"Expected {what}, found {len(found)} ({len(cls.sent())} sent in all)")
        return found

    @classmethod
    def assert_nothing_sent(cls) -> None:
        if cls.sent():
            raise AssertionError(f"Expected no mail, {len(cls.sent())} sent")

    @classmethod
    def deliver_component(
        cls,
        *,
        project: Any,
        component: str,
        props: dict[str, Any] | None = None,
        to: str | list[str],
        subject: str,
        from_addr: str | None = None,
    ) -> Message:
        html, _ = project.render_fragment(component, props or {})
        return cls.deliver(to=to, from_addr=from_addr, subject=subject, html=html)

    @classmethod
    def reset(cls) -> None:
        cls._driver = None
        cls._faked = False
        cls.default_from = None


def _deliver_queued(payload: dict[str, Any], _job: JobContext) -> dict[str, Any]:
    Mail.deliver(**payload)
    return {"sent_to": payload["to"]}


# Known in every process, so that a worker sends what a web process queued
builtin_job(QUEUE_JOB, _deliver_queued)
