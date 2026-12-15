"""Zero-dependency Mailer supporting .lynpy component HTML emails, ArrayDriver (tests),
LogDriver (dev), and stdlib smtplib SmtpDriver (with STARTTLS / SSL / AUTH).
"""

from __future__ import annotations

import smtplib
import sys
from dataclasses import dataclass, field
from email.message import EmailMessage
from typing import Any, TextIO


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


class LogDriver:
    def __init__(self, io: TextIO | None = None) -> None:
        self._io = io or sys.stdout

    def deliver(self, msg: Message) -> bool:
        self._io.write(f"[Lyn.Mail] To: {msg.to} | From: {msg.from_addr} | Subject: {msg.subject}\n")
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
    ) -> None:
        self._host = host
        self._port = int(port)
        self._username = username
        self._password = password
        self._use_tls = use_tls
        self._use_ssl = use_ssl
        self._timeout = float(timeout)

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

        cls = smtplib.SMTP_SSL if self._use_ssl else smtplib.SMTP
        with cls(self._host, self._port, timeout=self._timeout) as smtp:
            if self._use_tls and not self._use_ssl:
                smtp.starttls()
            if self._username and self._password:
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

    @classmethod
    def driver(cls) -> Any:
        if cls._driver is None:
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
            to=to,
            from_addr=from_addr or cls.default_from or "noreply@localhost",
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
        cls._driver = ArrayDriver()
        cls.default_from = None
