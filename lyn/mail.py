"""Zero-dependency Mailer supporting .lynpy component HTML emails, ArrayDriver (tests),
LogDriver (dev), and stdlib smtplib SmtpDriver (with STARTTLS / SSL / AUTH).
"""

from __future__ import annotations

import ipaddress
import re
import smtplib
import ssl
import sys
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.utils import formataddr
from typing import Any, TextIO

from .env import Env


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

        wants_auth = bool(self._username and self._password)
        encrypted = self._use_ssl or self._use_tls
        if wants_auth and not encrypted and not self._allow_plaintext_auth and not _is_loopback(self._host):
            raise RuntimeError(
                f"Refusing to send SMTP credentials to {self._host} without TLS: set use_tls=True or use_ssl=True"
            )

        if self._use_ssl:
            smtp_cm = smtplib.SMTP_SSL(self._host, self._port, timeout=self._timeout, context=self._ssl_context)
        else:
            smtp_cm = smtplib.SMTP(self._host, self._port, timeout=self._timeout)
        with smtp_cm as smtp:
            if self._use_tls and not self._use_ssl:
                # Raises SMTPNotSupportedError if the server doesn't offer STARTTLS: never falls back to plain text.
                smtp.starttls(context=self._ssl_context)
            if wants_auth:
                smtp.login(self._username, self._password)
            smtp.send_message(em)
        return True


class Mail:
    Message = Message
    ArrayDriver = ArrayDriver
    LogDriver = LogDriver
    SmtpDriver = SmtpDriver

    default_from: str | None = None
    _driver: Any = None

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

    @classmethod
    def fake(cls) -> ArrayDriver:
        drv = ArrayDriver()
        cls._driver = drv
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
        msg = Message(
            to=[_one_address(a) for a in to] if isinstance(to, (list, tuple)) else _one_address(to),
            from_addr=_one_address(from_addr or cls.default_from or "noreply@localhost"),
            subject=subject,
            html=html,
            text=text,
            headers=dict(headers or {}),
        )
        cls.driver().deliver(msg)
        return msg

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
        cls.default_from = None
