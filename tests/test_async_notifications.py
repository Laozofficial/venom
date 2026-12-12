"""Async notifications: notifyAsync and Notification.sendAsync go out through the async mailer and channels."""

import asyncio
import threading

import pytest

from venom.events import Dispatcher, Event
from venom.mail import Mail
from venom.mail.mailer import MailManager
from venom.notifications import MailMessage, Notifiable, Notification, NotificationFacade


class User(Notifiable):
    def __init__(this, id, email, name):
        this.id = id
        this.email = email
        this.name = name

    def getKey(this):
        return this.id


class PlainChannel:
    """A channel of your own with only send(): it runs on a worker thread."""

    sent: list = []

    def send(this, notifiable, notification):
        PlainChannel.sent.append((notifiable.id, notification.amount, threading.get_ident()))
        return "plain"


class AwaitedChannel:
    """A channel with sendAsync: it is awaited."""

    sent: list = []

    async def sendAsync(this, notifiable, notification):
        await asyncio.sleep(0)
        AwaitedChannel.sent.append((notifiable.id, notification.id))
        return "awaited"

    def send(this, notifiable, notification):
        raise AssertionError("the async path should not call send()")


class InvoicePaid(Notification):
    def __init__(this, amount):
        this.amount = amount

    def via(this, notifiable):
        return ["mail", PlainChannel, AwaitedChannel]

    def toMail(this, notifiable):
        return MailMessage().subject("Invoice paid").line(f"Your invoice of {this.amount} has been paid.")


@pytest.fixture(autouse=True)
def services(monkeypatch):
    manager = MailManager()
    manager.configure({"default": "array", "mailers": {"array": {"transport": "array"}},
                       "from": {"address": "hello@testbed.test", "name": "Testbed"}})
    monkeypatch.setattr(Mail, "manager", manager)
    monkeypatch.setattr(Event, "dispatcher", Dispatcher())
    monkeypatch.setattr(NotificationFacade, "_fake", None)
    PlainChannel.sent = []
    AwaitedChannel.sent = []


def test_notify_async_sends_on_every_channel_and_fires_the_events():
    events = []

    async def onSending(notifiable, notification, channel):
        events.append(("sending", channel.rsplit(".", 1)[-1]))

    Event.listen("notification.sending", onSending)
    Event.listen("notification.sent", lambda notifiable, notification, channel, response: events.append(("sent", response is not None)))
    ada = User(1, "ada@example.com", "Ada")

    asyncio.run(ada.notifyAsync(InvoicePaid(50)))
    message = Mail.mailer("array").transport().messages()[0]
    assert message.getSubject() == "Invoice paid" and [address.email for address in message.getTo()] == ["ada@example.com"]
    assert PlainChannel.sent[0][:2] == (1, 50) and PlainChannel.sent[0][2] != threading.get_ident()
    assert AwaitedChannel.sent[0][0] == 1 and AwaitedChannel.sent[0][1]
    assert events == [("sending", "mail"), ("sent", True), ("sending", "PlainChannel"), ("sent", True),
                      ("sending", "AwaitedChannel"), ("sent", True)]


def test_a_sending_listener_can_stop_a_channel_in_async_code():
    Event.listen("notification.sending", lambda notifiable, notification, channel: False if channel == "mail" else None)
    asyncio.run(NotificationFacade.sendAsync([User(1, "ada@example.com", "Ada"), User(2, "bob@example.com", "Bob")], InvoicePaid(5)))
    assert Mail.mailer("array").transport().messages() == []
    assert [entry[0] for entry in PlainChannel.sent] == [1, 2] and len(AwaitedChannel.sent) == 2


def test_on_demand_and_send_now_async():
    asyncio.run(NotificationFacade.route("mail", "ops@example.com").notifyNowAsync(InvoicePaid(9), ["mail"]))
    message = Mail.mailer("array").transport().messages()[0]
    assert [address.email for address in message.getTo()] == ["ops@example.com"] and PlainChannel.sent == []


def test_notification_fake_records_async_sends():
    Notification.fake()
    ada = User(1, "ada@example.com", "Ada")

    async def scenario():
        await ada.notifyAsync(InvoicePaid(50))
        await NotificationFacade.sendNowAsync(ada, InvoicePaid(60), ["mail"])

    asyncio.run(scenario())
    NotificationFacade.assertSentTo(ada, InvoicePaid, lambda notification: notification.amount == 50)
    NotificationFacade.assertSentVia(InvoicePaid, "mail", lambda notification: notification.amount == 60)
    NotificationFacade.assertCount(2)
    assert Mail.mailer("array").transport().messages() == [] and PlainChannel.sent == []
