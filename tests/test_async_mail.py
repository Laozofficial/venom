"""Async mail: sendAsync builds the same message, runs the same listeners, and delivers through the transport's sendAsync."""

import asyncio
import threading

import pytest

from tests.async_fakes import hidePackage, installFakeAiosmtplib
from venom.mail import Content, Envelope, Mail, Mailable
from venom.mail.mailer import MailManager
from venom.mail.transports import ArrayTransport, FailoverTransport, SmtpTransport, Transport, TransportException
from venom.support.asynchronous import runAsync


class Welcome(Mailable):
    def __init__(this, name):
        this.name = name

    def envelope(this):
        return Envelope(subject="Welcome " + this.name)

    def content(this):
        return Content(html=f"<p>Hello {this.name}</p>")


@pytest.fixture
def mail(monkeypatch):
    manager = MailManager()
    manager.configure({"default": "array", "mailers": {"array": {"transport": "array"}},
                       "from": {"address": "hello@testbed.test", "name": "Testbed"}})
    monkeypatch.setattr(Mail, "manager", manager)
    return manager


def test_send_async_delivers_through_the_array_transport_with_listeners(mail):
    seen = []
    Mail.sending(lambda message, mailable: seen.append(("sending", message.getSubject())))
    Mail.sent(lambda sent, mailable: seen.append(("sent", type(mailable).__name__)))

    async def scenario():
        await Mail.to("ada@example.com").send(Welcome("Ada"))
        await Mail.raw("just text", lambda message: message.to("ops@example.com").subject("Raw"))
        await Welcome("Bob").to("bob@example.com").send()

    asyncio.run(scenario())
    first, raw, third = Mail.mailer("array").transport().messages()
    assert first.getSubject() == "Welcome Ada" and "<p>Hello Ada</p>" in first.getHtmlBody()
    assert first.getFrom().email == "hello@testbed.test" and [address.email for address in first.getTo()] == ["ada@example.com"]
    assert raw.getTextBody() == "just text" and third.getSubject() == "Welcome Bob"
    assert seen[:2] == [("sending", "Welcome Ada"), ("sent", "Welcome")]


def test_a_sending_listener_can_stop_an_async_send(mail):
    Mail.sending(lambda message, mailable: False)
    assert runAsync(lambda: Mail.to("ada@example.com").send(Welcome("Ada"))) is None
    assert Mail.mailer("array").transport().messages() == []


def test_mail_fake_records_async_sends(mail):
    Mail.fake()

    async def scenario():
        await Mail.to("ada@example.com").send(Welcome("Ada"))
        await Mail.send(Welcome("Bob").to("bob@example.com"))

    asyncio.run(scenario())
    Mail.assertSent(Welcome, lambda sent: sent.hasTo("ada@example.com"))
    Mail.assertSent(Welcome, 2)
    Mail.assertNothingQueued()


def test_a_transport_of_your_own_runs_on_a_worker_thread(mail):
    threads = []

    class Pigeon(Transport):
        name = "pigeon"

        def send(this, message):
            threads.append(threading.get_ident())
            return ArrayTransport().send(message)

    mail.extend("pigeon", lambda config: Pigeon())
    mail.config["mailers"]["pigeon"] = {"transport": "pigeon"}
    runAsync(lambda: Mail.mailer("pigeon").to("ada@example.com").send(Welcome("Ada")))
    assert threads and threads[0] != threading.get_ident()


def test_failover_moves_on_in_async_code(mail):
    class Broken(Transport):
        name = "broken"

        def send(this, message):
            raise TransportException("down")

    backup = ArrayTransport()
    failover = FailoverTransport([Broken(), backup])
    mailer = Mail.mailer("array").setTransport(failover)
    runAsync(lambda: mailer.to("ada@example.com").send(Welcome("Ada")))
    assert len(backup.messages()) == 1 and failover._deadUntil


def test_smtp_sends_through_aiosmtplib_when_it_is_installed(monkeypatch, mail):
    sent = installFakeAiosmtplib(monkeypatch)
    transport = SmtpTransport({"host": "mail.test", "port": 587, "encryption": "tls", "username": "ada", "password": "pw"})
    mailer = Mail.mailer("array").setTransport(transport)
    runAsync(lambda: mailer.to("ada@example.com").send(Welcome("Ada")))
    options = sent[0]
    assert options["hostname"] == "mail.test" and options["port"] == 587 and options["start_tls"] is True and options["use_tls"] is False
    assert options["recipients"] == ["ada@example.com"] and options["username"] == "ada" and options["sender"] == "hello@testbed.test"
    assert b"Subject: Welcome Ada" in options["message"]

    sslTransport = SmtpTransport({"host": "mail.test", "port": 465})
    Mail.mailer("array").setTransport(sslTransport)
    runAsync(lambda: Mail.to("bob@example.com").send(Welcome("Bob")))
    assert sent[1]["use_tls"] is True and sent[1]["start_tls"] is False and sent[1]["username"] is None


def test_smtp_without_aiosmtplib_runs_the_sync_send_on_a_thread(monkeypatch, mail):
    hidePackage(monkeypatch, "aiosmtplib")
    calls = []
    transport = SmtpTransport({"host": "mail.test"})
    monkeypatch.setattr(transport, "send", lambda message: calls.append(threading.get_ident()) or "sent")
    Mail.mailer("array").setTransport(transport)
    runAsync(lambda: Mail.to("ada@example.com").send(Welcome("Ada")))
    assert calls and calls[0] != threading.get_ident()


def test_queue_and_later_async_put_the_mailable_on_the_queue(mail):
    Mail.fake()

    async def scenario():
        await Mail.to("ada@example.com").queue(Welcome("Ada"))
        await Mail.queue(Welcome("Bob").to("bob@example.com"))
        await Mail.to("cy@example.com").later(60, Welcome("Cy"))
        await Welcome("Di").to("di@example.com").queue()

    asyncio.run(scenario())
    Mail.assertQueued(Welcome, 4)
    Mail.assertQueued(Welcome, lambda queued: queued.hasTo("ada@example.com"))
    Mail.assertNothingSent()


def test_queue_async_pushes_a_send_queued_mailable_job(mail):
    from venom.queue import Bus, SendQueuedMailable

    saved = Bus.dispatcher._fake
    Bus.fake()
    try:
        runAsync(lambda: Mail.to("ada@example.com").queue(Welcome("Ada")))
        Bus.assertDispatched(SendQueuedMailable)
    finally:
        Bus.dispatcher._fake = saved
