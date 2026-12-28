"""Notifications, Laravel's way, inside the framework:

    class InvoicePaid(Notification):
        def __init__(this, invoice):
            this.invoice = invoice

        def via(this, notifiable):
            return ['mail', 'database']

        def toMail(this, notifiable):
            return (MailMessage().subject('Invoice paid').greeting('Hello!')
                    .line('Your invoice has been paid.').action('View invoice', url('/invoices/1'))
                    .line('Thank you for using our application!'))

        def toArray(this, notifiable):
            return {'invoice_id': this.invoice.id}

    user.notify(InvoicePaid(invoice))                       # the Notifiable mixin on the model
    Notification.send(users, InvoicePaid(invoice))          # the facade
    Notification.route('mail', 'taylor@example.com').notify(InvoicePaid(invoice))   # on demand

Channels: mail, database (venom notifications:table), broadcast (through venom.broadcasting),
plus any class with send(notifiable, notification) or Notification.extend(). A notification that
inherits ShouldQueue goes through the queue. Notification.fake() carries the assertions.

Async code awaits the same calls: `await user.notify(InvoicePaid(invoice))`,
`await Notification.send(users, notification)`. Mail goes out through the mailer's send;
a channel with a send(notifiable, notification) of its own is awaited, and any other channel
(database, broadcast, Slack, Vonage, yours) runs its send() on a worker thread.
"""

from __future__ import annotations

import json
import uuid as uuidLibrary
from typing import Any, Callable, Iterable

from venom.contracts import ShouldQueue
from venom.support.asynchronous import isAsync, runSync
from venom.support.awaitable import awaitable


def _classPath(target: Any) -> str:
    cls = target if isinstance(target, type) else type(target)
    return f"{cls.__module__}.{cls.__qualname__}"


def _matches(item: Any, wanted: Any) -> bool:
    if isinstance(wanted, type):
        return isinstance(item, wanted)
    if isinstance(wanted, str):
        return type(item).__name__ == wanted or _classPath(item) == wanted
    return item is wanted or type(item) is type(wanted)


# Messages ---------------------------------------------------------------------------------------------------


class Action:
    def __init__(this, text: str, url: str) -> None:
        this.text = text
        this.url = url


class SimpleMessage:
    """The lines, greeting, action and salutation shared by the mail message and anything else that
    renders them (a Slack message would, when it comes)."""

    def __init__(this) -> None:
        this.level = "info"
        this.subjectLine: str | None = None
        this.greetingLine: str | None = None
        this.salutationLine: str | None = None
        this.introLines: list[Any] = []
        this.outroLines: list[Any] = []
        this.actionText: str | None = None
        this.actionUrl: str | None = None
        this.displayableActionUrl: str | None = None

    def success(this) -> "SimpleMessage":
        this.level = "success"
        return this

    def error(this) -> "SimpleMessage":
        this.level = "error"
        return this

    def setLevel(this, level: str) -> "SimpleMessage":
        this.level = level
        return this

    def subject(this, subject: str) -> "SimpleMessage":
        this.subjectLine = subject
        return this

    def greeting(this, greeting: str) -> "SimpleMessage":
        this.greetingLine = greeting
        return this

    def salutation(this, salutation: str) -> "SimpleMessage":
        this.salutationLine = salutation
        return this

    def line(this, line: Any) -> "SimpleMessage":
        return this.with_(line)

    def lineIf(this, condition: Any, line: Any) -> "SimpleMessage":
        return this.line(line) if condition else this

    def lines(this, lines: Iterable[Any]) -> "SimpleMessage":
        for line in lines:
            this.line(line)
        return this

    def linesIf(this, condition: Any, lines: Iterable[Any]) -> "SimpleMessage":
        return this.lines(lines) if condition else this

    def with_(this, line: Any) -> "SimpleMessage":
        if isinstance(line, Action):
            return this.action(line.text, line.url)
        if this.actionText is None:
            this.introLines.append(this._formatLine(line))
        else:
            this.outroLines.append(this._formatLine(line))
        return this

    def _formatLine(this, line: Any) -> Any:
        if isinstance(line, (list, tuple)):
            return " ".join(str(part) for part in line)
        return line

    def action(this, text: str, url: str) -> "SimpleMessage":
        this.actionText = text
        this.actionUrl = url
        return this

    def toArray(this) -> dict[str, Any]:
        return {
            "level": this.level, "subject": this.subjectLine, "greeting": this.greetingLine, "salutation": this.salutationLine,
            "introLines": list(this.introLines), "outroLines": list(this.outroLines), "actionText": this.actionText,
            "actionUrl": this.actionUrl, "displayableActionUrl": this.displayableActionUrl or this.actionUrl,
            "actionColor": this.level if this.level in ("success", "error") else "primary",
        }


class MailMessage(SimpleMessage):
    """What toMail() returns. Rendered with the mail components, or with your own view / markdown."""

    def __init__(this) -> None:
        super().__init__()
        this.viewName: str | None = None
        this.viewData: dict[str, Any] = {}
        this.markdownView: str | None = "notifications.email"
        this.themeName: str | None = None
        this.fromAddress: Any = None
        this.replyToAddresses: list[Any] = []
        this.ccAddresses: list[Any] = []
        this.bccAddresses: list[Any] = []
        this.toAddresses: list[Any] = []
        this.attachmentsList: list[Any] = []
        this.rawAttachments: list[tuple[bytes, str, dict[str, Any]]] = []
        this.priorityLevel: int | None = None
        this.mailerName: str | None = None
        this.tags: list[str] = []
        this.metadataMap: dict[str, str] = {}
        this.callbacks: list[Callable] = []

    def view(this, view: str | list | dict, data: dict[str, Any] | None = None) -> "MailMessage":
        this.viewName = view  # type: ignore[assignment]
        this.viewData = dict(data or {})
        this.markdownView = None
        return this

    def text(this, textView: str, data: dict[str, Any] | None = None) -> "MailMessage":
        view = this.viewName if isinstance(this.viewName, dict) else {"html": this.viewName} if this.viewName else {}
        this.viewName = {**view, "text": textView}  # type: ignore[assignment]
        this.viewData.update(data or {})
        return this

    def markdown(this, view: str, data: dict[str, Any] | None = None) -> "MailMessage":
        this.markdownView = view
        this.viewData = dict(data or {})
        return this

    def theme(this, theme: str) -> "MailMessage":
        this.themeName = theme
        return this

    def from_(this, address: str, name: str | None = None) -> "MailMessage":
        this.fromAddress = (address, name)
        return this

    def replyTo(this, address: Any, name: str | None = None) -> "MailMessage":
        this.replyToAddresses.append((address, name) if isinstance(address, str) else address)
        return this

    def cc(this, address: Any, name: str | None = None) -> "MailMessage":
        this.ccAddresses.append((address, name) if isinstance(address, str) else address)
        return this

    def bcc(this, address: Any, name: str | None = None) -> "MailMessage":
        this.bccAddresses.append((address, name) if isinstance(address, str) else address)
        return this

    def to(this, address: Any, name: str | None = None) -> "MailMessage":
        this.toAddresses.append((address, name) if isinstance(address, str) else address)
        return this

    def attach(this, file: Any, options: dict[str, Any] | None = None) -> "MailMessage":
        from venom.mail.mailables import Attachment

        attachment = file if isinstance(file, Attachment) else Attachment.fromPath(file)
        if options:
            if options.get("as"):
                attachment.as_(options["as"])
            if options.get("mime"):
                attachment.withMime(options["mime"])
        this.attachmentsList.append(attachment)
        return this

    def attachMany(this, files: Iterable[Any]) -> "MailMessage":
        for file in files:
            this.attach(file)
        return this

    def attachData(this, data: bytes | str, name: str, options: dict[str, Any] | None = None) -> "MailMessage":
        from venom.mail.mailables import Attachment

        attachment = Attachment.fromData(data, name)
        if options and options.get("mime"):
            attachment.withMime(options["mime"])
        this.attachmentsList.append(attachment)
        return this

    def priority(this, level: int) -> "MailMessage":
        this.priorityLevel = level
        return this

    def mailer(this, name: str) -> "MailMessage":
        this.mailerName = name
        return this

    def tag(this, value: str) -> "MailMessage":
        this.tags.append(value)
        return this

    def metadata(this, key: str, value: Any) -> "MailMessage":
        this.metadataMap[key] = str(value)
        return this

    def withSymfonyMessage(this, callback: Callable) -> "MailMessage":
        return this.withMessage(callback)

    def withMessage(this, callback: Callable) -> "MailMessage":
        this.callbacks.append(callback)
        return this

    def data(this) -> dict[str, Any]:
        return {**this.toArray(), **this.viewData}

    def render(this) -> str:
        from venom.mail import Mail

        return Mail.renderer().renderContent(this.toMailable(), _blankMessage())[0] or ""

    def toMailable(this) -> Any:
        """The Mailable the mail channel sends: the mail layer does the rest."""
        from venom.mail.mailables import Content, Envelope
        from venom.mail.mailable import Mailable

        message = this

        class NotificationMailable(Mailable):
            def envelope(this) -> Envelope:
                return Envelope(
                    from_=message.fromAddress, to=list(message.toAddresses), cc=list(message.ccAddresses),
                    bcc=list(message.bccAddresses), replyTo=list(message.replyToAddresses),
                    subject=message.subjectLine, tags=list(message.tags), metadata=dict(message.metadataMap),
                    using=list(message.callbacks),
                )

            def content(this) -> Content:
                if message.markdownView:
                    return Content(markdown=message.markdownView, with_=message.data())
                view = message.viewName
                if isinstance(view, dict):
                    return Content(view=view.get("html"), text=view.get("text"), with_=message.data())
                if isinstance(view, (list, tuple)):
                    return Content(view=view[0], text=view[1] if len(view) > 1 else None, with_=message.data())
                return Content(view=view, with_=message.data())

            def attachments(this) -> list[Any]:
                return list(message.attachmentsList)

        mailable = NotificationMailable()
        if message.themeName:
            mailable.theme = message.themeName  # type: ignore[assignment]
        if message.priorityLevel is not None:
            mailable.priority(message.priorityLevel)
        if message.mailerName:
            mailable.mailer(message.mailerName)
        return mailable


def _blankMessage() -> Any:
    from venom.mail.message import Message

    return Message()


class DatabaseMessage:
    def __init__(this, data: dict[str, Any] | None = None) -> None:
        this.data = dict(data or {})


class BroadcastMessage:
    def __init__(this, data: dict[str, Any] | None = None) -> None:
        this.data = dict(data or {})
        this.connection: str | None = None
        this.queue: str | None = None

    def onConnection(this, connection: str) -> "BroadcastMessage":
        this.connection = connection
        return this

    def onQueue(this, queue: str) -> "BroadcastMessage":
        this.queue = queue
        return this


# The notification itself --------------------------------------------------------------------------------------


class Notification:
    """Subclass, implement via() and a to<Channel>() method per channel."""

    id: str | None = None
    locale: str | None = None
    connection: str | None = None
    queue: str | None = None
    delay: Any = None
    tries: int | None = None
    timeout: int | None = None
    backoff: Any = None
    afterCommit: bool = False

    def via(this, notifiable: Any) -> list[Any]:
        return ["mail"]

    def toMail(this, notifiable: Any) -> Any:
        raise NotImplementedError(f"{_classPath(this)} is sent by mail but has no toMail() method.")

    def toArray(this, notifiable: Any) -> dict[str, Any]:
        return {key: value for key, value in vars(this).items() if not key.startswith("_") and key not in ("id", "locale")}

    def toDatabase(this, notifiable: Any) -> Any:
        return this.toArray(notifiable)

    def toBroadcast(this, notifiable: Any) -> Any:
        return BroadcastMessage(this.toArray(notifiable))

    def shouldSend(this, notifiable: Any, channel: str) -> bool:
        return True

    def databaseType(this, notifiable: Any = None) -> str:
        return _classPath(this)

    def broadcastType(this) -> str:
        return _classPath(this)

    def onConnection(this, connection: str | None) -> "Notification":
        this.connection = connection
        return this

    def onQueue(this, queue: str | None) -> "Notification":
        this.queue = queue
        return this

    def withLocale(this, locale: str) -> "Notification":
        this.locale = locale
        return this

    def viaQueues(this) -> dict[str, str]:
        return {}

    def viaConnections(this) -> dict[str, str]:
        return {}

    def withDelay(this, notifiable: Any = None, channel: str | None = None) -> Any:
        return this.delay

    @classmethod
    def fake(cls) -> "NotificationFake":
        return NotificationFacade.fake()


@awaitable
class AnonymousNotifiable:
    """Notification.route('mail', 'x@example.com').route('slack', hook).notify(notification)."""

    def __init__(this) -> None:
        this.routes: dict[str, Any] = {}

    def route(this, channel: str, route: Any) -> "AnonymousNotifiable":
        if channel == "database":
            raise ValueError("The database channel does not support on-demand notifications.")
        this.routes[channel] = route
        return this

    def routeNotificationFor(this, channel: str, notification: Any = None) -> Any:
        return this.routes.get(channel)

    def notify(this, notification: Notification) -> None:
        NotificationFacade.send(this, notification)

    def notifyNow(this, notification: Notification, channels: list[Any] | None = None) -> None:
        NotificationFacade.sendNow(this, notification, channels)

    async def _notifyAsync(this, notification: Notification) -> None:
        await NotificationFacade._sendAsync(this, notification)

    async def _notifyNowAsync(this, notification: Notification, channels: list[Any] | None = None) -> None:
        await NotificationFacade._sendNowAsync(this, notification, channels)

    def getKey(this) -> Any:
        return None


@awaitable
class Notifiable:
    """Mix into a model: user.notify(...), user.notifications(), user.unreadNotifications()."""

    def notify(this, notification: Notification) -> None:
        NotificationFacade.send(this, notification)

    def notifyNow(this, notification: Notification, channels: list[Any] | None = None) -> None:
        NotificationFacade.sendNow(this, notification, channels)

    async def _notifyAsync(this, notification: Notification) -> None:
        """notify() for async code: queued as notify() would be, or sent without blocking the event loop."""
        await NotificationFacade._sendAsync(this, notification)

    async def _notifyNowAsync(this, notification: Notification, channels: list[Any] | None = None) -> None:
        await NotificationFacade._sendNowAsync(this, notification, channels)

    def routeNotificationFor(this, channel: str, notification: Any = None) -> Any:
        method = getattr(this, f"routeNotificationFor{channel[:1].upper()}{channel[1:]}", None)
        if callable(method):
            try:
                return method(notification)
            except TypeError:
                return method()
        if channel == "database":
            return this
        if channel == "mail":
            email = _attribute(this, "email")
            name = _attribute(this, "name")
            return {email: name} if email and name else email
        return None

    def notifications(this) -> Any:
        if DatabaseNotification is None:
            from venom.database import NoDatabaseConfigured

            raise NoDatabaseConfigured(
                "notifications() needs a model for the notifications table. The database package's bridge "
                "registers one (VenomORM's does); with another ORM call useDatabaseNotificationModel(YourModel).")
        return DatabaseNotification.query().where("notifiable_type", _morphClass(this)).where("notifiable_id", this.getKey()).orderByDesc("created_at")

    def readNotifications(this) -> Any:
        return this.notifications().whereNotNull("read_at")

    def unreadNotifications(this) -> Any:
        return this.notifications().whereNull("read_at")


def _headline(name: str) -> str:
    """InvoicePaid becomes "Invoice Paid", the subject Laravel picks when none is given."""
    import re

    return " ".join(re.findall(r"[A-Z]?[a-z0-9]+|[A-Z]+(?![a-z])", name)) or name


def _attribute(target: Any, name: str) -> Any:
    getter = getattr(target, "getAttribute", None)
    if callable(getter):
        try:
            value = getter(name)
            if value is not None:
                return value
        except Exception:  # noqa: BLE001
            pass
    value = getattr(target, name, None)
    return None if callable(value) else value


def _morphClass(target: Any) -> str:
    getter = getattr(target, "getMorphClass", None)
    if callable(getter):
        return str(getter())
    return _classPath(target)


# Channels -----------------------------------------------------------------------------------------------------


@awaitable
class MailChannel:
    def send(this, notifiable: Any, notification: Notification) -> Any:
        outgoing = this._mailable(notifiable, notification)
        if outgoing is None:
            return None
        mailer, mailable = outgoing
        return mailer.send(mailable)

    async def _sendAsync(this, notifiable: Any, notification: Notification) -> Any:
        """The mailable is made on a worker thread (toMail may read the database), then sent with send."""
        outgoing = await runSync(this._mailable, notifiable, notification)
        if outgoing is None:
            return None
        mailer, mailable = outgoing
        return await mailer._sendAsync(mailable)

    def _mailable(this, notifiable: Any, notification: Notification) -> tuple[Any, Any] | None:
        """The mailer and the mailable for this notification, or None when there is nothing to send or nobody to send it to."""
        from venom.mail import Mail
        from venom.mail.mailable import Mailable

        message = notification.toMail(notifiable)
        if message is None:
            return None
        if isinstance(message, Mailable):
            return Mail.mailer(message.mailerName()), message
        if message.subjectLine is None:
            message.subjectLine = _headline(type(notification).__name__)
        mailable = message.toMailable()
        if not message.toAddresses:
            recipient = notifiable.routeNotificationFor("mail", notification) if hasattr(notifiable, "routeNotificationFor") else None
            if not recipient:
                return None
            mailable.to(recipient)
        if notification.locale:
            mailable.locale(notification.locale) if hasattr(mailable, "locale") else None
        return Mail.mailer(message.mailerName), mailable


class DatabaseChannel:
    def send(this, notifiable: Any, notification: Notification) -> Any:
        payload = this.buildPayload(notifiable, notification)
        from venom.database import Database

        Database.connection(needed="The database notification channel").table("notifications").insert(payload)
        return payload

    def buildPayload(this, notifiable: Any, notification: Notification) -> dict[str, Any]:
        data = notification.toDatabase(notifiable) if hasattr(notification, "toDatabase") else notification.toArray(notifiable)
        if isinstance(data, DatabaseMessage):
            data = data.data
        from venom.support.carbon import Carbon

        now = Carbon.now().strftime("%Y-%m-%d %H:%M:%S")
        return {
            "id": notification.id or str(uuidLibrary.uuid4()),
            "type": notification.databaseType(notifiable),
            "notifiable_type": _morphClass(notifiable),
            "notifiable_id": notifiable.getKey() if hasattr(notifiable, "getKey") else getattr(notifiable, "id", None),
            "data": json.dumps(data, default=str),
            "read_at": None,
            "created_at": now,
            "updated_at": now,
        }


class BroadcastChannel:
    """Sends the notification over broadcasting, as the event Laravel Echo's .notification() listens for."""

    EVENT = r"Illuminate\Notifications\Events\BroadcastNotificationCreated"

    def send(this, notifiable: Any, notification: Notification) -> Any:
        from venom.broadcasting import manager

        message = notification.toBroadcast(notifiable)
        data = dict(message.data if isinstance(message, BroadcastMessage) else (message or {}))
        payload = {**data, "id": notification.id, "type": notification.broadcastType()}
        channels = this.channelsFor(notifiable, notification)
        event = _BroadcastNotificationCreated(channels, payload, this.EVENT)
        if isinstance(message, BroadcastMessage) and message.connection:
            event.broadcastConnection = message.connection
        manager.event(event)
        return payload

    def channelsFor(this, notifiable: Any, notification: Notification) -> list[Any]:
        from venom.broadcasting import PrivateChannel

        broadcastOn = getattr(notification, "broadcastOn", None)
        if callable(broadcastOn):
            channels = broadcastOn()
            if channels:
                return channels if isinstance(channels, list) else [channels]
        custom = getattr(notifiable, "receivesBroadcastNotificationsOn", None)
        if callable(custom):
            found = custom(notification) if _acceptsArgument(custom) else custom()
            return [PrivateChannel(str(item)) if isinstance(item, str) else item for item in (found if isinstance(found, list) else [found])]
        # app.Models.User with id 1 listens on private-app.Models.User.1, as Laravel's App.Models.User.1
        cls = type(notifiable)
        module = cls.__module__
        base = module if module.endswith("." + cls.__name__) else f"{module}.{cls.__name__}"
        key = notifiable.getKey() if hasattr(notifiable, "getKey") else getattr(notifiable, "id", "")
        return [PrivateChannel(f"{base}.{key}")]


class _BroadcastNotificationCreated:
    broadcastConnection: Any = None

    def __init__(this, channels: list[Any], payload: dict[str, Any], name: str) -> None:
        this._channels = channels
        this._payload = payload
        this._name = name

    def broadcastOn(this) -> list[Any]:
        return this._channels

    def broadcastAs(this) -> str:
        return this._name

    def broadcastWith(this) -> dict[str, Any]:
        return this._payload


def _acceptsArgument(callback: Callable[..., Any]) -> bool:
    import inspect

    try:
        return len(inspect.signature(callback).parameters) >= 1
    except (TypeError, ValueError):
        return False


class ChannelManager:
    def __init__(this) -> None:
        this.customCreators: dict[str, Callable[[], Any]] = {}
        this.channels: dict[str, Any] = {}

    def extend(this, name: str, creator: Callable[[], Any]) -> None:
        this.customCreators[name] = creator
        this.channels.pop(name, None)

    def driver(this, name: Any) -> Any:
        if isinstance(name, type):
            return name()
        if not isinstance(name, str):
            return name
        if name not in this.channels:
            if name in this.customCreators:
                this.channels[name] = this.customCreators[name]()
            elif name == "mail":
                this.channels[name] = MailChannel()
            elif name == "database":
                this.channels[name] = DatabaseChannel()
            elif name == "broadcast":
                this.channels[name] = BroadcastChannel()
            elif name == "slack":
                from venom.notifications.channels import SlackWebhookChannel

                this.channels[name] = SlackWebhookChannel()
            elif name in ("vonage", "nexmo"):
                from venom.notifications.channels import VonageSmsChannel

                this.channels[name] = VonageSmsChannel()
            else:
                raise ValueError(f"Notification channel [{name}] is not defined. Register it with Notification.extend('{name}', creator).")
        return this.channels[name]

    def reset(this) -> None:
        this.channels = {}


def _channelName(channel: Any) -> str:
    if isinstance(channel, str):
        return channel
    return _classPath(channel)


# Sending ------------------------------------------------------------------------------------------------------


@awaitable
class NotificationSender:
    def __init__(this, manager: ChannelManager) -> None:
        this.manager = manager

    def send(this, notifiables: Any, notification: Notification) -> None:
        notifiables = this._formatNotifiables(notifiables)
        if isinstance(notification, ShouldQueue):
            return this.queueNotification(notifiables, notification)
        this.sendNow(notifiables, notification)

    def sendNow(this, notifiables: Any, notification: Notification, channels: list[Any] | None = None) -> None:
        for notifiable, copy, channel in this._deliveries(notifiables, notification, channels):
            this.sendToNotifiable(notifiable, copy, channel)

    def _deliveries(this, notifiables: Any, notification: Notification, channels: list[Any] | None) -> list[tuple[Any, Notification, Any]]:
        """One (notifiable, notification copy, channel) for each send, the copies of one notifiable sharing an id."""
        deliveries = []
        for notifiable in this._formatNotifiables(notifiables):
            viaChannels = channels if channels is not None else list(notification.via(notifiable) or [])
            if not viaChannels:
                continue
            notificationId = notification.id or str(uuidLibrary.uuid4())
            for channel in viaChannels:
                copy = _copyNotification(notification)
                copy.id = notificationId
                deliveries.append((notifiable, copy, channel))
        return deliveries

    def sendToNotifiable(this, notifiable: Any, notification: Notification, channel: Any) -> None:
        from venom.events import Event

        name = _channelName(channel)
        if not notification.shouldSend(notifiable, name):
            return
        if Event.until("notification.sending", [notifiable, notification, name]) is False:
            return
        response = this.manager.driver(channel).send(notifiable, notification)
        Event.dispatch("notification.sent", [notifiable, notification, name, response])

    # Async: the same deliveries, events and channels, awaited.

    async def _sendAsync(this, notifiables: Any, notification: Notification) -> None:
        notifiables = this._formatNotifiables(notifiables)
        if isinstance(notification, ShouldQueue):
            return await runSync(this.queueNotification, notifiables, notification)
        await this._sendNowAsync(notifiables, notification)

    async def _sendNowAsync(this, notifiables: Any, notification: Notification, channels: list[Any] | None = None) -> None:
        for notifiable, copy, channel in this._deliveries(notifiables, notification, channels):
            await this._sendToNotifiableAsync(notifiable, copy, channel)

    async def _sendToNotifiableAsync(this, notifiable: Any, notification: Notification, channel: Any) -> None:
        from venom.events import Event

        name = _channelName(channel)
        if not notification.shouldSend(notifiable, name):
            return
        if await Event._untilAsync("notification.sending", [notifiable, notification, name]) is False:
            return
        driver = this.manager.driver(channel)
        sendAsync = getattr(driver, "_sendAsync", None)
        if sendAsync is not None:
            response = await sendAsync(notifiable, notification)
        elif isAsync(driver.send):          # a channel of your own written as `async def send`
            response = await driver.send(notifiable, notification)
        else:
            response = await runSync(driver.send, notifiable, notification)
        await Event._dispatchAsync("notification.sent", [notifiable, notification, name, response])

    def queueNotification(this, notifiables: Any, notification: Notification) -> None:
        from venom.queue import Bus

        original = notification
        for notifiable in notifiables:
            notificationId = original.id or str(uuidLibrary.uuid4())
            for channel in list(original.via(notifiable) or []):
                copy = _copyNotification(original)
                copy.id = notificationId
                name = _channelName(channel)
                job = SendQueuedNotifications(notifiable, copy, [channel])
                job.connection = (original.viaConnections() or {}).get(name) or original.connection
                job.queue = (original.viaQueues() or {}).get(name) or original.queue
                job.tries = original.tries
                job.timeout = original.timeout
                job.backoff = original.backoff
                delay = original.withDelay(notifiable, name)
                if isinstance(delay, dict):
                    delay = delay.get(name)
                if delay:
                    job.delay(delay)
                if original.afterCommit:
                    job.afterCommit()
                Bus.dispatch(job)

    def _formatNotifiables(this, notifiables: Any) -> list[Any]:
        if notifiables is None:
            return []
        if isinstance(notifiables, (list, tuple, set)):
            return list(notifiables)
        if hasattr(notifiables, "all") and callable(notifiables.all) and not hasattr(notifiables, "routeNotificationFor"):
            return list(notifiables.all())
        return [notifiables]


def _copyNotification(notification: Notification) -> Notification:
    import copy

    return copy.copy(notification)


class SendQueuedNotifications:
    """The job a queued notification rides on. Defined here so the queue module stays unaware of us."""

    def __init__(this, notifiable: Any, notification: Notification, channels: list[Any]) -> None:
        this.notifiable = notifiable
        this.notification = notification
        this.channels = channels

    def displayName(this) -> str:
        return _classPath(this.notification)

    def handle(this) -> None:
        NotificationFacade.sendNow(this.notifiable, this.notification, this.channels)

    def failed(this, exception: BaseException) -> None:
        if hasattr(this.notification, "failed"):
            this.notification.failed(exception)


def _makeQueuedJobClass() -> None:
    """SendQueuedNotifications becomes a real queue Job once the queue module is importable."""
    global SendQueuedNotifications
    from venom.queue import Job

    base = SendQueuedNotifications

    class QueuedNotificationJob(Job):
        def __init__(this, notifiable: Any, notification: Notification, channels: list[Any]) -> None:
            this.notifiable = notifiable
            this.notification = notification
            this.channels = channels

        def displayName(this) -> str:
            return _classPath(this.notification)

        def handle(this) -> None:
            NotificationFacade.sendNow(this.notifiable, this.notification, this.channels)

        def failed(this, exception: BaseException) -> None:
            if hasattr(this.notification, "failed"):
                this.notification.failed(exception)

    QueuedNotificationJob.__name__ = base.__name__
    QueuedNotificationJob.__qualname__ = base.__qualname__
    SendQueuedNotifications = QueuedNotificationJob


# Database notifications as a model ----------------------------------------------------------------------------


DatabaseNotification: Any = None


def useDatabaseNotificationModel(model: Any) -> None:
    """The model Notifiable.notifications() queries: anything with query().where(...).orderByDesc(...).
    VenomORM's bridge registers venomorm.venom.DatabaseNotification; another ORM registers its own."""
    global DatabaseNotification
    DatabaseNotification = model


# Fake and facade ----------------------------------------------------------------------------------------------


class NotificationFake:
    def __init__(this, only: list[Any] | None = None) -> None:
        this.only = only or []
        this.notifications: list[dict[str, Any]] = []
        this.locale: str | None = None

    def shouldFake(this, notification: Notification) -> bool:
        return not this.only or any(_matches(notification, wanted) for wanted in this.only)

    def record(this, notifiable: Any, notification: Notification, channels: list[Any]) -> None:
        notificationId = notification.id or str(uuidLibrary.uuid4())
        for channel in channels:
            this.notifications.append({"notifiable": notifiable, "notification": notification, "channel": _channelName(channel), "id": notificationId})

    def sent(this, notifiable: Any, notification: Any, callback: Callable[..., bool] | None = None) -> list[Notification]:
        found = []
        for entry in this.notifications:
            if not _sameNotifiable(entry["notifiable"], notifiable) or not _matches(entry["notification"], notification):
                continue
            if callback is None or _callWithChannel(callback, entry):
                found.append(entry["notification"])
        return found

    def sentTo(this, notifiable: Any, notification: Any, callback: Callable[..., bool] | None = None) -> list[Notification]:
        return this.sent(notifiable, notification, callback)

    def hasSent(this, notifiable: Any, notification: Any) -> bool:
        return bool(this.sent(notifiable, notification))

    def assertSentTo(this, notifiables: Any, notification: Any, callback: Any = None) -> None:
        for notifiable in _asList(notifiables):
            if isinstance(callback, int):
                count = len(this.sent(notifiable, notification))
                assert count == callback, f"The expected [{_wantedName(notification)}] notification was sent {count} times instead of {callback} times."
                continue
            assert this.sent(notifiable, notification, callback), f"The expected [{_wantedName(notification)}] notification was not sent."

    def assertSentToTimes(this, notifiable: Any, notification: Any, times: int = 1) -> None:
        this.assertSentTo(notifiable, notification, times)

    def assertNotSentTo(this, notifiables: Any, notification: Any, callback: Callable[..., bool] | None = None) -> None:
        for notifiable in _asList(notifiables):
            assert not this.sent(notifiable, notification, callback), f"The unexpected [{_wantedName(notification)}] notification was sent."

    def assertNothingSent(this) -> None:
        assert not this.notifications, f"Notifications were sent unexpectedly: {[_classPath(entry['notification']) for entry in this.notifications]}"

    def assertNothingSentTo(this, notifiables: Any) -> None:
        for notifiable in _asList(notifiables):
            assert not any(_sameNotifiable(entry["notifiable"], notifiable) for entry in this.notifications), "Notifications were sent unexpectedly."

    def assertSentTimes(this, notification: Any, times: int = 1) -> None:
        count = len({entry["id"] for entry in this.notifications if _matches(entry["notification"], notification)})
        assert count == times, f"The expected [{_wantedName(notification)}] notification was sent {count} times instead of {times} times."

    def assertCount(this, expected: int) -> None:
        count = len({entry["id"] for entry in this.notifications})
        assert count == expected, f"Expected {expected} notifications to be sent, but {count} were sent."

    def assertSentOnDemand(this, notification: Any, callback: Callable[..., bool] | None = None) -> None:
        found = [entry for entry in this.notifications if isinstance(entry["notifiable"], AnonymousNotifiable) and _matches(entry["notification"], notification)
                 and (callback is None or _callWithChannel(callback, entry))]
        assert found, f"The expected on-demand [{_wantedName(notification)}] notification was not sent."

    def assertSentOnDemandTimes(this, notification: Any, times: int = 1) -> None:
        count = len({entry["id"] for entry in this.notifications if isinstance(entry["notifiable"], AnonymousNotifiable) and _matches(entry["notification"], notification)})
        assert count == times, f"The expected on-demand [{_wantedName(notification)}] notification was sent {count} times instead of {times} times."

    def assertSentVia(this, notification: Any, channel: str, callback: Callable[..., bool] | None = None) -> None:
        """The notification went out on this channel (slack, vonage, mail...). The callback receives
        the notification, the channel list and the notifiable, as with assertSentTo."""
        found = [entry for entry in this.notifications if entry["channel"] == channel and _matches(entry["notification"], notification)
                 and (callback is None or _callWithChannel(callback, entry))]
        assert found, f"The expected [{_wantedName(notification)}] notification was not sent on the [{channel}] channel."

    def assertNotSentVia(this, notification: Any, channel: str) -> None:
        found = [entry for entry in this.notifications if entry["channel"] == channel and _matches(entry["notification"], notification)]
        assert not found, f"The [{_wantedName(notification)}] notification was sent on the [{channel}] channel unexpectedly."

    def sentNotifications(this) -> list[dict[str, Any]]:
        return list(this.notifications)


def _asList(notifiables: Any) -> list[Any]:
    if isinstance(notifiables, (list, tuple, set)):
        return list(notifiables)
    if hasattr(notifiables, "all") and callable(notifiables.all) and not hasattr(notifiables, "routeNotificationFor"):
        return list(notifiables.all())
    return [notifiables]


def _sameNotifiable(left: Any, right: Any) -> bool:
    if left is right:
        return True
    if isinstance(left, AnonymousNotifiable) or isinstance(right, AnonymousNotifiable):
        return isinstance(left, AnonymousNotifiable) and isinstance(right, AnonymousNotifiable) and left.routes == right.routes
    if type(left) is not type(right):
        return False
    leftKey = left.getKey() if hasattr(left, "getKey") else getattr(left, "id", None)
    rightKey = right.getKey() if hasattr(right, "getKey") else getattr(right, "id", None)
    return leftKey is not None and leftKey == rightKey


def _callWithChannel(callback: Callable, entry: dict[str, Any]) -> bool:
    import inspect

    try:
        count = len([parameter for parameter in inspect.signature(callback).parameters.values()
                     if parameter.kind in (parameter.POSITIONAL_ONLY, parameter.POSITIONAL_OR_KEYWORD)])
    except (TypeError, ValueError):
        count = 1
    arguments = [entry["notification"], [entry["channel"]], entry["notifiable"]]
    return bool(callback(*arguments[:max(1, min(count, 3))]))


def _wantedName(wanted: Any) -> str:
    if isinstance(wanted, type):
        return wanted.__name__
    return str(wanted) if isinstance(wanted, str) else type(wanted).__name__


@awaitable
class NotificationFacade:
    channels = ChannelManager()
    sender = NotificationSender(channels)
    _fake: NotificationFake | None = None
    defaultLocale: str | None = None

    @classmethod
    def send(cls, notifiables: Any, notification: Notification) -> None:
        if cls._recordedByFake(notifiables, notification):
            return
        cls.sender.send(notifiables, notification)

    @classmethod
    def sendNow(cls, notifiables: Any, notification: Notification, channels: list[Any] | None = None) -> None:
        if cls._recordedByFake(notifiables, notification, channels):
            return
        cls.sender.sendNow(notifiables, notification, channels)

    @classmethod
    async def _sendAsync(cls, notifiables: Any, notification: Notification) -> None:
        if cls._recordedByFake(notifiables, notification):
            return
        await cls.sender._sendAsync(notifiables, notification)

    @classmethod
    async def _sendNowAsync(cls, notifiables: Any, notification: Notification, channels: list[Any] | None = None) -> None:
        if cls._recordedByFake(notifiables, notification, channels):
            return
        await cls.sender._sendNowAsync(notifiables, notification, channels)

    @classmethod
    def _recordedByFake(cls, notifiables: Any, notification: Notification, channels: list[Any] | None = None) -> bool:
        """With Notification.fake() on, record the notification instead of sending it; True when it was."""
        if cls._fake is None or not cls._fake.shouldFake(notification):
            return False
        for notifiable in cls.sender._formatNotifiables(notifiables):
            cls._fake.record(notifiable, notification, channels if channels is not None else list(notification.via(notifiable) or []))
        return True

    @classmethod
    def route(cls, channel: str, route: Any) -> AnonymousNotifiable:
        return AnonymousNotifiable().route(channel, route)

    @classmethod
    def routes(cls, routes: dict[str, Any]) -> AnonymousNotifiable:
        notifiable = AnonymousNotifiable()
        for channel, route in routes.items():
            notifiable.route(channel, route)
        return notifiable

    @classmethod
    def channel(cls, name: Any = None) -> Any:
        return cls.channels.driver(name or "mail")

    @classmethod
    def driver(cls, name: Any = None) -> Any:
        return cls.channel(name)

    @classmethod
    def extend(cls, name: str, creator: Callable[[], Any]) -> None:
        cls.channels.extend(name, creator)

    @classmethod
    def locale(cls, locale: str) -> "type[NotificationFacade]":
        cls.defaultLocale = locale
        return cls

    @classmethod
    def fake(cls, only: list[Any] | None = None) -> NotificationFake:
        cls._fake = NotificationFake(only)
        return cls._fake

    @classmethod
    def restore(cls) -> None:
        cls._fake = None

    @classmethod
    def _fakeOrFail(cls) -> NotificationFake:
        if cls._fake is None:
            raise RuntimeError("Call Notification.fake() before asserting on sent notifications.")
        return cls._fake

    @classmethod
    def assertSentTo(cls, notifiables: Any, notification: Any, callback: Any = None) -> None:
        cls._fakeOrFail().assertSentTo(notifiables, notification, callback)

    @classmethod
    def assertSentToTimes(cls, notifiable: Any, notification: Any, times: int = 1) -> None:
        cls._fakeOrFail().assertSentToTimes(notifiable, notification, times)

    @classmethod
    def assertNotSentTo(cls, notifiables: Any, notification: Any, callback: Callable[..., bool] | None = None) -> None:
        cls._fakeOrFail().assertNotSentTo(notifiables, notification, callback)

    @classmethod
    def assertNothingSent(cls) -> None:
        cls._fakeOrFail().assertNothingSent()

    @classmethod
    def assertNothingSentTo(cls, notifiables: Any) -> None:
        cls._fakeOrFail().assertNothingSentTo(notifiables)

    @classmethod
    def assertSentTimes(cls, notification: Any, times: int = 1) -> None:
        cls._fakeOrFail().assertSentTimes(notification, times)

    @classmethod
    def assertCount(cls, expected: int) -> None:
        cls._fakeOrFail().assertCount(expected)

    @classmethod
    def assertSentOnDemand(cls, notification: Any, callback: Callable[..., bool] | None = None) -> None:
        cls._fakeOrFail().assertSentOnDemand(notification, callback)

    @classmethod
    def assertSentOnDemandTimes(cls, notification: Any, times: int = 1) -> None:
        cls._fakeOrFail().assertSentOnDemandTimes(notification, times)

    @classmethod
    def assertSentVia(cls, notification: Any, channel: str, callback: Callable[..., bool] | None = None) -> None:
        cls._fakeOrFail().assertSentVia(notification, channel, callback)

    @classmethod
    def assertNotSentVia(cls, notification: Any, channel: str) -> None:
        cls._fakeOrFail().assertNotSentVia(notification, channel)

    @classmethod
    def sent(cls, notifiable: Any, notification: Any, callback: Callable[..., bool] | None = None) -> list[Notification]:
        return cls._fakeOrFail().sent(notifiable, notification, callback)

    @classmethod
    def sentTo(cls, notifiable: Any, notification: Any, callback: Callable[..., bool] | None = None) -> list[Notification]:
        return cls._fakeOrFail().sent(notifiable, notification, callback)

    @classmethod
    def sentNotifications(cls) -> list[dict[str, Any]]:
        return cls._fakeOrFail().sentNotifications()


def _facadeOnTheBaseClass() -> None:
    """Laravel has a Notification base class and a Notification facade. One import covers both here:
    `class InvoicePaid(Notification)` and `Notification.send(users, InvoicePaid())`."""
    for name in ["send", "sendNow", "_sendAsync", "_sendNowAsync", "route", "routes", "channel", "driver", "extend", "fake", "restore", "assertSentTo",
                 "assertSentToTimes", "assertNotSentTo", "assertNothingSent", "assertNothingSentTo", "assertSentTimes",
                 "assertCount", "assertSentOnDemand", "assertSentOnDemandTimes", "assertSentVia", "assertNotSentVia", "sent", "sentTo", "sentNotifications"]:
        setattr(Notification, name, classmethod(_delegate(name)))


def _delegate(name: str) -> Callable:
    def method(cls, *args: Any, **kwargs: Any) -> Any:
        return getattr(NotificationFacade, name)(*args, **kwargs)

    method.__name__ = name
    return method


_facadeOnTheBaseClass()


def bootNotifications(app: Any) -> None:
    NotificationFacade.channels.reset()
    NotificationFacade._fake = None
    _makeQueuedJobClass()


__all__ = ["Action", "AnonymousNotifiable", "BroadcastChannel", "BroadcastMessage", "ChannelManager", "DatabaseChannel", "DatabaseMessage",
           "DatabaseNotification", "useDatabaseNotificationModel", "MailChannel", "MailMessage", "Notifiable", "Notification", "NotificationFacade", "NotificationFake",
           "NotificationSender", "SendQueuedNotifications", "SimpleMessage", "bootNotifications"]
