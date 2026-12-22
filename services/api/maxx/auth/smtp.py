"""A small SMTP client for Python on Cloudflare Workers, which has no sockets of its own.

The Workers runtime opens the connection and checks the server's certificate when it is upgraded, so
the password is never sent in the clear. The conversation itself is the usual one (RFC 5321):
EHLO, STARTTLS, EHLO, AUTH PLAIN, MAIL FROM, RCPT TO, DATA.
"""

from __future__ import annotations

import base64
from collections.abc import Awaitable, Callable
from email import policy
from email.message import EmailMessage
from email.utils import parseaddr
from typing import Protocol

from maxx.config import settings


class Wire(Protocol):
    async def read(self) -> bytes: ...  # b"" once the server has closed the connection
    async def write(self, data: bytes) -> None: ...
    async def start_tls(self) -> None: ...
    async def close(self) -> None: ...


class SmtpError(OSError):
    """The server refused a step. Holds the step and the reply code, never the credentials."""


class _Talk:
    def __init__(self, wire: Wire):
        self.wire, self.buffer = wire, b""

    async def reply(self) -> int:
        while True:
            line, found, rest = self.buffer.partition(b"\r\n")
            if found:
                self.buffer = rest
                if len(line) < 3 or not line[:3].isdigit():
                    raise SmtpError("unreadable reply")
                if line[3:4] != b"-":  # a dash means more lines of the same reply follow
                    return int(line[:3])
                continue
            more = await self.wire.read()
            if not more:
                raise SmtpError("connection closed")
            self.buffer += more

    async def say(self, step: str, line: bytes, expected: int) -> None:
        await self.wire.write(line + b"\r\n")
        code = await self.reply()
        if code // 100 != expected:
            raise SmtpError(f"{step} answered {code}")


def _address(value: str) -> str:
    address = parseaddr(value)[1]
    if not address or any(c in address for c in "\r\n <>"):
        raise SmtpError("unusable address")
    return address


async def converse(wire: Wire, message: EmailMessage) -> None:
    sender, recipient = _address(message["From"]), _address(message["To"])
    body = message.as_bytes(policy=policy.SMTP)
    if not body.endswith(b"\r\n"):
        body += b"\r\n"
    talk = _Talk(wire)
    if await talk.reply() // 100 != 2:
        raise SmtpError("server not ready")
    hello = b"EHLO " + sender.rpartition("@")[2].encode()
    await talk.say("EHLO", hello, 2)
    await talk.say("STARTTLS", b"STARTTLS", 2)
    if talk.buffer:  # anything already here was sent before encryption and cannot be trusted
        raise SmtpError("data before encryption")
    await wire.start_tls()
    await talk.say("EHLO", hello, 2)
    if settings.smtp_user:
        login = f"\0{settings.smtp_user}\0{settings.smtp_password}".encode()
        await talk.say("AUTH", b"AUTH PLAIN " + base64.b64encode(login), 2)
    await talk.say("MAIL FROM", f"MAIL FROM:<{sender}>".encode(), 2)
    await talk.say("RCPT TO", f"RCPT TO:<{recipient}>".encode(), 2)
    await talk.say("DATA", b"DATA", 3)
    # A line that starts with a dot is doubled; a lone dot ends the message.
    stuffed = b"\r\n".join(
        b"." + line if line.startswith(b".") else line for line in body.split(b"\r\n")
    )
    await talk.say("message", stuffed + b".", 2)
    await wire.write(b"QUIT\r\n")


def sender(connect: Callable[[str, int], Awaitable[Wire]]):
    """A replacement for maxx.auth.mail.send_smtp that talks over `connect`."""

    async def send(message: EmailMessage) -> None:
        wire = await connect(settings.smtp_host, settings.smtp_port)
        try:
            await converse(wire, message)
        finally:
            await wire.close()

    return send
