"""The Workers mail client against a scripted server."""

import asyncio
import base64

import pytest

from maxx.auth import mail, smtp
from maxx.config import settings


class Server:
    def __init__(self, refuse="", early=b""):
        self.refuse, self.early = refuse, early
        self.out, self.log, self.secure, self.data = (
            [b"220-hi\r\n220 re", b"ady\r\n"],
            [],
            False,
            None,
        )

    async def read(self):
        return self.out.pop(0) if self.out else b""

    async def start_tls(self):
        self.secure = True

    async def close(self):
        self.log.append("closed")

    async def write(self, chunk):
        if self.data is not None:
            self.data = chunk
            self.out.append(b"250 queued\r\n")
            self.data, self.message = None, chunk
            return
        line = chunk.decode().strip()
        self.log.append((self.secure, line))
        if self.refuse and line.startswith(self.refuse):
            self.out.append(b"535 no\r\n")
        elif line.startswith("EHLO"):
            self.out += [b"250-server\r\n250-STARTTLS\r\n", b"250 AUTH PLAIN\r\n"]
        elif line == "DATA":
            self.data = b""
            self.out.append(b"354 go\r\n")
        else:
            self.out.append(b"220 ok\r\n" + (self.early if line == "STARTTLS" else b""))


@pytest.fixture(autouse=True)
def account(monkeypatch):
    monkeypatch.setattr(settings, "smtp_user", "user")
    monkeypatch.setattr(settings, "smtp_password", "pass word")
    monkeypatch.setattr(settings, "email_from", "Maxx <hello@maxx.example>")


def deliver(server):
    async def connect(host, port):
        return server

    message = mail.compose("buyer@shop.example", "Héllo", "One\n.dot line\nEnd", "<p>One</p>")
    asyncio.run(smtp.sender(connect)(message))


def test_the_password_is_sent_only_after_encryption_and_the_message_arrives_whole():
    server = Server()
    deliver(server)
    assert [line.split()[0] for secure, line in server.log[:-1] if not secure] == [
        "EHLO",
        "STARTTLS",
    ]
    auth = next(line for secure, line in server.log[:-1] if line.startswith("AUTH") and secure)
    assert base64.b64decode(auth.split()[-1]) == b"\0user\0pass word"
    lines = [line for _, line in server.log[:-1]]
    assert "MAIL FROM:<hello@maxx.example>" in lines and "RCPT TO:<buyer@shop.example>" in lines
    assert server.message.endswith(b"\r\n.\r\n") and b"\r\n..dot line\r\n" in server.message
    assert b"\n" not in server.message.replace(b"\r\n", b"")
    assert server.log[-1] == "closed"


@pytest.mark.parametrize("step", ["EHLO", "STARTTLS", "AUTH", "MAIL", "RCPT", "DATA"])
def test_a_refused_step_stops_and_never_shows_the_password(step):
    server = Server(refuse=step)
    with pytest.raises(smtp.SmtpError) as failure:
        deliver(server)
    assert "pass" not in str(failure.value) and server.log[-1] == "closed"
    if step == "STARTTLS":
        assert not any("AUTH" in line for _, line in server.log[:-1])


def test_replies_injected_before_encryption_are_refused():
    with pytest.raises(smtp.SmtpError):
        deliver(Server(early=b"250 fake\r\n"))


def test_a_refusal_reaches_the_outbox_as_a_delivery_error(monkeypatch):
    async def refuse(message):
        raise smtp.SmtpError("RCPT TO answered 550")

    monkeypatch.setattr(settings, "email_mode", "smtp")
    monkeypatch.setattr(settings, "smtp_host", "mail.example")
    monkeypatch.setattr(mail, "send_smtp", refuse)
    with pytest.raises(mail.DeliveryError):
        asyncio.run(mail.deliver("buyer@shop.example", "Hi", "text"))
