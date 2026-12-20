"""The Mailer, the manager behind the Mail facade, and Mail.fake().

    Mail.to(user).cc(manager).send(OrderShipped(order))
    Mail.mailer('postmark').to(user).send(Invoice(order))
    Mail.send('emails.welcome', {'user': user}, lambda message: message.to(user.email).subject('Welcome'))
    Mail.raw('Plain text', lambda message: message.to('ops@example.com'))
    Mail.extend('pigeon', lambda config: PigeonTransport(config))      # config/mail.py: {'transport': 'pigeon'}

    Mail.fake()
    Mail.assertSent(OrderShipped, lambda mail: mail.hasTo(user.email))

    await Mail.to(user).send(OrderShipped(order))                  # async code: nothing blocks the event loop
"""

from __future__ import annotations

import threading
from typing import Any, Callable

from venom.mail.mailable import Mailable
from venom.mail.mailables import Address, Attachment, Content, Envelope, Headers
from venom.mail.markdown import Markdown
from venom.mail.message import Message, SentMessage
from venom.mail.transports import (
    ArrayTransport,
    FailoverTransport,
    LogTransport,
    MailgunTransport,
    PostmarkTransport,
    ResendTransport,
    RoundRobinTransport,
    SendmailTransport,
    SesTransport,
    SmtpTransport,
    Transport,
    _sendWithTransportAsync,
)
from venom.support.asynchronous import runSync
from venom.support.awaitable import awaitable, syncCode


class Renderer:
    """Turns a mailable's content into the HTML and text bodies."""

    def __init__(this, markdown: Markdown) -> None:
        this.markdown = markdown

    def renderContent(this, mailable: Mailable, message: Message) -> tuple[str | None, str | None]:
        content = mailable.resolvedContent()
        data = {**mailable.viewData(), "message": message}
        html: str | None = None
        text: str | None = None
        if content.markdown:
            theme = mailable.resolvedTheme()
            html = this.markdown.render(content.markdown, data, theme=theme)
            text = this.markdown.renderText(content.markdown, data)
        elif content.view:
            html = this.renderView(content.view, data)
        elif content.htmlString is not None:
            html = content.htmlString
        elif content.html is not None:
            html = content.html
        if content.text:
            text = this.renderView(content.text, data)
        return html, text

    def renderView(this, view: str, data: dict[str, Any]) -> str:
        from venom.view import Fang, view as makeView

        if Fang.exists(view):
            return makeView(view, data).render()
        raise FileNotFoundError(f"Mail view [{view}] not found. Create resources/views/{view.replace('.', '/')}.fang.html.")


@awaitable
class Mailer:
    """One configured mailer: a transport plus the from / reply-to / to overrides."""

    def __init__(this, name: str, transport: Transport, renderer: Renderer) -> None:
        this.name = name
        this._transport = transport
        this.renderer = renderer
        this._from: Address | None = None
        this._replyTo: Address | None = None
        this._returnPath: str | None = None
        this._to: list[Address] = []
        this.sending: list[Callable[[Message, Mailable | None], Any]] = []
        this.sent: list[Callable[[SentMessage, Mailable | None], Any]] = []

    def transport(this) -> Transport:
        return this._transport

    def setTransport(this, transport: Transport) -> "Mailer":
        this._transport = transport
        return this

    def alwaysFrom(this, address: str, name: str | None = None) -> "Mailer":
        this._from = Address(address, name)
        return this

    def alwaysReplyTo(this, address: str, name: str | None = None) -> "Mailer":
        this._replyTo = Address(address, name)
        return this

    def alwaysReturnPath(this, address: str) -> "Mailer":
        this._returnPath = address
        return this

    def alwaysTo(this, address: str, name: str | None = None) -> "Mailer":
        """Every message goes here instead of its real recipients: the local-development safety net."""
        this._to = [Address(address, name)]
        return this

    # Entry points -----------------------------------------------------------------------------------

    def to(this, users: Any, name: str | None = None) -> "PendingMail":
        return PendingMail(this).to(users, name)

    def cc(this, users: Any, name: str | None = None) -> "PendingMail":
        return PendingMail(this).cc(users, name)

    def bcc(this, users: Any, name: str | None = None) -> "PendingMail":
        return PendingMail(this).bcc(users, name)

    def send(this, view: Any, data: dict[str, Any] | None = None, callback: Callable[[Message], Any] | None = None) -> SentMessage | None:
        """send(mailable), or Laravel's older send(view, data, callback)."""
        if isinstance(view, Mailable):
            return this.sendMailable(view)
        return this._sendViews(view, data or {}, callback)

    def queue(this, view: Any, queue: str | None = None) -> SentMessage | None:
        """Push the mailable onto the queue as a SendQueuedMailable job. A plain view is sent now."""
        if not isinstance(view, Mailable):
            return this.send(view)
        from venom.queue import Bus, SendQueuedMailable

        view.mailer(this.name)
        job = _queuedMailableJob(view, queue)
        Bus.dispatch(job)
        return None

    def later(this, delay: Any, view: Any, queue: str | None = None) -> SentMessage | None:
        if not isinstance(view, Mailable):
            return this.send(view)
        from venom.queue import Bus, SendQueuedMailable

        view.mailer(this.name)
        job = _queuedMailableJob(view, queue)
        job.delay(delay)
        Bus.dispatch(job)
        return None

    async def _queueAsync(this, view: Any, queue: str | None = None) -> SentMessage | None:
        """queue() for async code: the job is pushed without blocking the event loop. A plain view is sent now."""
        if not isinstance(view, Mailable):
            return await this._sendAsync(view)
        from venom.queue import Bus

        view.mailer(this.name)
        await Bus._dispatchAsync(_queuedMailableJob(view, queue))
        return None

    async def _laterAsync(this, delay: Any, view: Any, queue: str | None = None) -> SentMessage | None:
        if not isinstance(view, Mailable):
            return await this._sendAsync(view)
        from venom.queue import Bus

        view.mailer(this.name)
        job = _queuedMailableJob(view, queue)
        job.delay(delay)
        await Bus._dispatchAsync(job)
        return None

    def raw(this, text: str, callback: Callable[[Message], Any]) -> SentMessage | None:
        return this._sendViews({"raw": text}, {}, callback)

    def html(this, html: str, callback: Callable[[Message], Any]) -> SentMessage | None:
        return this._sendViews({"html": html}, {}, callback)

    def plain(this, view: str, data: dict[str, Any] | None = None, callback: Callable[[Message], Any] | None = None) -> SentMessage | None:
        return this._sendViews({"text": view}, data or {}, callback)

    def render(this, view: Any, data: dict[str, Any] | None = None) -> str:
        if isinstance(view, Mailable):
            return view.render()
        html, text = this._renderNamed(view, data or {}, Message())
        return html if html is not None else (text or "")

    # Building the message ---------------------------------------------------------------------------

    # Async -----------------------------------------------------------------------------------------
    #
    # await Mail.to(user).send(OrderShipped(order)). The message is built (envelope, views,
    # attachments) on a worker thread, as a mailable's content may read the database; then the
    # sending listeners run, the transport's send delivers it, and the sent listeners run.

    async def _sendAsync(this, view: Any, data: dict[str, Any] | None = None, callback: Callable[[Message], Any] | None = None) -> SentMessage | None:
        if isinstance(view, Mailable):
            return await this._sendMailableAsync(view)
        message = await runSync(this._viewMessage, view, data or {}, callback)
        return await this._sendMessageAsync(message, None)

    async def _sendMailableAsync(this, mailable: Mailable) -> SentMessage | None:
        message = await runSync(this.buildMessage, mailable)
        return await this._sendMessageAsync(message, mailable)

    async def _sendMessageAsync(this, message: Message, mailable: Mailable | None) -> SentMessage | None:
        if not this._readyToSend(message, mailable):
            return None
        sent = await _sendWithTransportAsync(this._transport, message)
        this._afterSending(sent, mailable)
        return sent

    async def _rawAsync(this, text: str, callback: Callable[[Message], Any]) -> SentMessage | None:
        return await this._sendAsync({"raw": text}, {}, callback)

    async def _htmlAsync(this, html: str, callback: Callable[[Message], Any]) -> SentMessage | None:
        return await this._sendAsync({"html": html}, {}, callback)

    async def _plainAsync(this, view: str, data: dict[str, Any] | None = None, callback: Callable[[Message], Any] | None = None) -> SentMessage | None:
        return await this._sendAsync({"text": view}, data or {}, callback)

    def sendMailable(this, mailable: Mailable) -> SentMessage | None:
        return this.sendMessage(this.buildMessage(mailable), mailable)

    def buildMessage(this, mailable: Mailable) -> Message:
        """The message a mailable makes: envelope, rendered views, attachments, headers and callbacks."""
        message = Message()
        envelope = mailable.resolvedEnvelope()
        this._applyEnvelope(message, envelope)
        html, text = this.renderer.renderContent(mailable, message)
        this._applyBodies(message, html, text)
        for attachment in mailable.resolvedAttachments():
            message.attach(attachment)
        this._applyHeaders(message, mailable.resolvedHeaders(), envelope)
        for callback in mailable.messageCallbacks():
            callback(message)
        return message

    def _applyEnvelope(this, message: Message, envelope: Envelope) -> None:
        if envelope.from_:
            message.from_(envelope.from_)
        for address in envelope.to:
            message.to(address)
        for address in envelope.cc:
            message.cc(address)
        for address in envelope.bcc:
            message.bcc(address)
        for address in envelope.replyTo:
            message.replyTo(address)
        if envelope.subject is not None:
            message.subject(envelope.subject)

    def _applyBodies(this, message: Message, html: str | None, text: str | None) -> None:
        if html is not None:
            message.html(html)
        if text is not None:
            message.text(text)

    def _applyHeaders(this, message: Message, headers: Headers, envelope: Envelope) -> None:
        if headers.messageId:
            message.messageId(headers.messageId)
        if headers.references:
            message.header("References", headers.referencesString())
        for name, value in headers.text.items():
            message.header(name, value)
        for tag in envelope.tags:
            message.tag(tag)
        for key, value in envelope.metadata.items():
            message.metadata(key, value)

    def _sendViews(this, view: Any, data: dict[str, Any], callback: Callable[[Message], Any] | None) -> SentMessage | None:
        return this.sendMessage(this._viewMessage(view, data, callback), None)

    def _viewMessage(this, view: Any, data: dict[str, Any], callback: Callable[[Message], Any] | None) -> Message:
        message = Message()
        html, text = this._renderNamed(view, {**data, "message": message}, message)
        this._applyBodies(message, html, text)
        if callback is not None:
            callback(message)
        return message

    def _renderNamed(this, view: Any, data: dict[str, Any], message: Message) -> tuple[str | None, str | None]:
        """Laravel's view argument: 'name', ['html', 'text'], or {'html': ..., 'text': ..., 'raw': ...}."""
        html = text = None
        if isinstance(view, str):
            html = this.renderer.renderView(view, data)
        elif isinstance(view, (list, tuple)):
            if len(view) > 0 and view[0]:
                html = this.renderer.renderView(view[0], data)
            if len(view) > 1 and view[1]:
                text = this.renderer.renderView(view[1], data)
        elif isinstance(view, dict):
            if view.get("html"):
                html = view["html"] if "<" in view["html"] and not this._viewExists(view["html"]) else this.renderer.renderView(view["html"], data)
            if view.get("text"):
                text = this.renderer.renderView(view["text"], data)
            if view.get("raw"):
                text = view["raw"]
            if view.get("markdown"):
                html = this.renderer.markdown.render(view["markdown"], data)
                text = this.renderer.markdown.renderText(view["markdown"], data)
        return html, text

    def _viewExists(this, name: str) -> bool:
        from venom.view import Fang

        try:
            return Fang.exists(name)
        except Exception:
            return False

    def sendMessage(this, message: Message, mailable: Mailable | None) -> SentMessage | None:
        if not this._readyToSend(message, mailable):
            return None
        sent = this._transport.send(message)
        this._afterSending(sent, mailable)
        return sent

    def _readyToSend(this, message: Message, mailable: Mailable | None) -> bool:
        """Apply the always-from/to settings and ask the sending listeners; False when one stopped it."""
        this._applyGlobals(message)
        if not message.recipients():
            raise ValueError("The message has no recipients. Call Mail.to(...) or message.to(...) first.")
        for listener in this.sending:
            if listener(message, mailable) is False:
                return False
        return True

    def _afterSending(this, sent: SentMessage, mailable: Mailable | None) -> None:
        for listener in this.sent:
            listener(sent, mailable)

    def _applyGlobals(this, message: Message) -> None:
        if this._from and message.getFrom() is None:
            message.from_(this._from)
        if this._replyTo and not message.getReplyTo():
            message.replyTo(this._replyTo)
        if this._returnPath:
            message.returnPath(this._returnPath)
        if this._to:
            original = ", ".join(address.toString() for address in message.getTo())
            if original:
                message.header("X-To", original)
            message.forgetTo().forgetCc().forgetBcc()
            for address in this._to:
                message.to(address)


def _queuedMailableJob(mailable: Mailable, queue: str | None):
    """A SendQueuedMailable carrying the mailable's own connection, queue, delay and afterCommit settings,
    read as plain values only: the Mailable class has queue() and delay() methods of its own."""
    from venom.queue import SendQueuedMailable

    def setting(name: str) -> Any:
        value = getattr(mailable, name, None)
        return None if callable(value) else value

    job = SendQueuedMailable(mailable)
    job.connection = setting("connection")
    job.queue = queue or setting("queue")
    if setting("delay"):
        job.delay(setting("delay"))
    if setting("afterCommit") is True:
        job.afterCommit()
    return job


@awaitable
class PendingMail:
    """`Mail.to(...)` before `.send(mailable)`: the recipients travel on the mailable."""

    def __init__(this, mailer: Mailer) -> None:
        this.mailer = mailer
        this._to: list[Address] = []
        this._cc: list[Address] = []
        this._bcc: list[Address] = []
        this._locale: str | None = None

    def to(this, users: Any, name: str | None = None) -> "PendingMail":
        this._to.extend(Address.parseMany(users, name))
        return this

    def cc(this, users: Any, name: str | None = None) -> "PendingMail":
        this._cc.extend(Address.parseMany(users, name))
        return this

    def bcc(this, users: Any, name: str | None = None) -> "PendingMail":
        this._bcc.extend(Address.parseMany(users, name))
        return this

    def locale(this, locale: str) -> "PendingMail":
        this._locale = locale
        return this

    def fill(this, mailable: Mailable) -> Mailable:
        if this._to:
            mailable.to(this._to)
        if this._cc:
            mailable.cc(this._cc)
        if this._bcc:
            mailable.bcc(this._bcc)
        if this._locale:
            mailable.locale(this._locale)
        return mailable

    def send(this, mailable: Mailable) -> SentMessage | None:
        from venom.contracts import ShouldQueue

        if isinstance(mailable, ShouldQueue):
            return this.queue(mailable)
        return this.mailer.send(this.fill(mailable))

    def sendNow(this, mailable: Mailable) -> SentMessage | None:
        return this.mailer.send(this.fill(mailable))

    async def _sendAsync(this, mailable: Mailable) -> SentMessage | None:
        """send() for async code. A ShouldQueue mailable is queued, as with send(), without blocking."""
        from venom.contracts import ShouldQueue

        if isinstance(mailable, ShouldQueue):
            return await this._queueAsync(mailable)
        return await this.mailer._sendAsync(this.fill(mailable))

    async def _sendNowAsync(this, mailable: Mailable) -> SentMessage | None:
        return await this.mailer._sendAsync(this.fill(mailable))

    def queue(this, mailable: Mailable) -> SentMessage | None:
        return this.mailer.queue(this.fill(mailable))

    def later(this, delay: Any, mailable: Mailable) -> SentMessage | None:
        return this.mailer.later(delay, this.fill(mailable))

    async def _queueAsync(this, mailable: Mailable) -> SentMessage | None:
        return await this.mailer._queueAsync(this.fill(mailable))

    async def _laterAsync(this, delay: Any, mailable: Mailable) -> SentMessage | None:
        return await this.mailer._laterAsync(delay, this.fill(mailable))


class MailManager:
    """config/mail.py in, mailers out. The Mail facade forwards to the current one."""

    def __init__(this) -> None:
        this.config: dict[str, Any] = {}
        this.services: dict[str, Any] = {}
        this.markdown = Markdown()
        this.renderer = Renderer(this.markdown)
        this._mailers: dict[str, Mailer] = {}
        this._transports: dict[str, Transport] = {}
        this._customCreators: dict[str, Callable[[dict[str, Any]], Transport]] = {}
        this._fake: "MailFake | None" = None
        this._lock = threading.Lock()

    def configure(this, settings: dict[str, Any] | None, services: dict[str, Any] | None = None) -> None:
        this.config = dict(settings) if isinstance(settings, dict) else {}
        this.services = dict(services) if isinstance(services, dict) else {}
        this.markdown.configure(this.config.get("markdown"))
        this._mailers = {}
        this._transports = {}
        this._fake = None

    # Mailers ----------------------------------------------------------------------------------------

    def getDefaultDriver(this) -> str:
        return str(this.config.get("default") or "log")

    def setDefaultDriver(this, name: str) -> None:
        this.config["default"] = name

    def mailer(this, name: str | None = None) -> Mailer:
        if this._fake is not None:
            return this._fake.mailer(name)
        name = name or this.getDefaultDriver()
        with this._lock:
            if name not in this._mailers:
                this._mailers[name] = this._build(name)
            return this._mailers[name]

    def driver(this, name: str | None = None) -> Mailer:
        return this.mailer(name)

    def _mailerConfig(this, name: str) -> dict[str, Any]:
        mailers = this.config.get("mailers") or {}
        if name in mailers:
            return dict(mailers[name])
        if name in _BUILT_IN:
            return {"transport": name}
        raise ValueError(f"Mailer [{name}] is not defined. Add it to config/mail.py under 'mailers'.")

    def _build(this, name: str) -> Mailer:
        mailer = Mailer(name, this.transportFor(name), this.renderer)
        sender = this.config.get("from") or {}
        if isinstance(sender, dict) and sender.get("address"):
            mailer.alwaysFrom(sender["address"], sender.get("name"))
        elif isinstance(sender, str) and sender:
            mailer.alwaysFrom(sender)
        replyTo = this.config.get("reply_to") or {}
        if isinstance(replyTo, dict) and replyTo.get("address"):
            mailer.alwaysReplyTo(replyTo["address"], replyTo.get("name"))
        if this.config.get("return_path"):
            mailer.alwaysReturnPath(str(this.config["return_path"]))
        to = this.config.get("to") or {}
        if isinstance(to, dict) and to.get("address"):
            mailer.alwaysTo(to["address"], to.get("name"))
        return mailer

    def transportFor(this, name: str) -> Transport:
        """One transport per configured mailer, shared with any failover or round robin that names it,
        so `Mail.mailer('array').transport().messages()` sees what a failover delivered there."""
        if name not in this._transports:
            this._transports[name] = this.createTransport(this._mailerConfig(name))
        return this._transports[name]

    def createTransport(this, settings: dict[str, Any]) -> Transport:
        transport = str(settings.get("transport") or settings.get("driver") or "").lower()
        if transport in this._customCreators:
            return this._customCreators[transport](settings)
        if transport == "smtp":
            return SmtpTransport(settings)
        if transport == "sendmail":
            return SendmailTransport(settings)
        if transport == "log":
            return LogTransport(settings)
        if transport == "array":
            return ArrayTransport(settings)
        if transport == "failover":
            return FailoverTransport([this.transportFor(name) for name in settings.get("mailers") or []],
                                     int(settings.get("retry_after") or 60))
        if transport == "roundrobin":
            return RoundRobinTransport([this.transportFor(name) for name in settings.get("mailers") or []],
                                       int(settings.get("retry_after") or 60))
        if transport == "ses":
            return SesTransport({**(this.services.get("ses") or {}), **settings})
        if transport == "mailgun":
            return MailgunTransport({**(this.services.get("mailgun") or {}), **settings})
        if transport == "postmark":
            return PostmarkTransport({**(this.services.get("postmark") or {}), **settings})
        if transport == "resend":
            return ResendTransport({**(this.services.get("resend") or {}), **settings})
        raise ValueError(f"Unsupported mail transport [{transport}]. Register it with Mail.extend('{transport}', factory).")

    def extend(this, transport: str, creator: Callable[[dict[str, Any]], Transport]) -> "MailManager":
        """Your own engine: creator(config) returns a Transport with a send(message) method."""
        this._customCreators[transport.lower()] = creator
        this._mailers = {}
        this._transports = {}
        return this

    def purge(this, name: str | None = None) -> None:
        if name is None:
            this._mailers = {}
            this._transports = {}
        else:
            this._mailers.pop(name, None)
            this._transports.pop(name, None)

    # Faking -----------------------------------------------------------------------------------------

    def fake(this) -> "MailFake":
        this._fake = MailFake(this)
        return this._fake

    def restore(this) -> None:
        this._fake = None

    def isFaking(this) -> bool:
        return this._fake is not None


_BUILT_IN = {"smtp", "sendmail", "log", "array", "ses", "mailgun", "postmark", "resend"}


class MailFake:
    """Records mailables instead of sending them, with Laravel's assertions."""

    def __init__(this, manager: MailManager) -> None:
        this.manager = manager
        this.sentMailables: list[Mailable] = []
        this.queuedMailables: list[Mailable] = []
        this._mailers: dict[str, "FakeMailer"] = {}

    def mailer(this, name: str | None = None) -> "FakeMailer":
        name = name or this.manager.getDefaultDriver()
        if name not in this._mailers:
            this._mailers[name] = FakeMailer(this, name)
        return this._mailers[name]

    def recordSent(this, mailable: Mailable) -> None:
        this.sentMailables.append(mailable)

    def recordQueued(this, mailable: Mailable) -> None:
        this.queuedMailables.append(mailable)

    # Queries ----------------------------------------------------------------------------------------

    def sent(this, mailable: Any, callback: Callable[[Mailable], bool] | None = None) -> list[Mailable]:
        return [item for item in this.sentMailables if _matchesMailable(item, mailable) and (callback is None or callback(item))]

    def queued(this, mailable: Any, callback: Callable[[Mailable], bool] | None = None) -> list[Mailable]:
        return [item for item in this.queuedMailables if _matchesMailable(item, mailable) and (callback is None or callback(item))]

    def hasSent(this, mailable: Any) -> bool:
        return bool(this.sent(mailable))

    def hasQueued(this, mailable: Any) -> bool:
        return bool(this.queued(mailable))

    # Assertions -------------------------------------------------------------------------------------

    def assertSent(this, mailable: Any, callback: Callable[[Mailable], bool] | int | None = None) -> None:
        if isinstance(callback, int):
            count = len(this.sent(mailable))
            assert count == callback, f"The expected [{_name(mailable)}] mailable was sent {count} times instead of {callback} times."
            return
        assert this.sent(mailable, callback), f"The expected [{_name(mailable)}] mailable was not sent."

    def assertNotSent(this, mailable: Any, callback: Callable[[Mailable], bool] | None = None) -> None:
        assert not this.sent(mailable, callback), f"The unexpected [{_name(mailable)}] mailable was sent."

    def assertNothingSent(this) -> None:
        names = ", ".join(type(item).__name__ for item in this.sentMailables)
        assert not this.sentMailables, f"The following mailables were sent unexpectedly: {names}"

    def assertSentCount(this, count: int) -> None:
        assert len(this.sentMailables) == count, f"The total number of mailables sent was {len(this.sentMailables)} instead of {count}."

    def assertSentTimes(this, mailable: Any, times: int = 1) -> None:
        this.assertSent(mailable, times)

    def assertQueued(this, mailable: Any, callback: Callable[[Mailable], bool] | int | None = None) -> None:
        if isinstance(callback, int):
            count = len(this.queued(mailable))
            assert count == callback, f"The expected [{_name(mailable)}] mailable was queued {count} times instead of {callback} times."
            return
        assert this.queued(mailable, callback), f"The expected [{_name(mailable)}] mailable was not queued."

    def assertNotQueued(this, mailable: Any, callback: Callable[[Mailable], bool] | None = None) -> None:
        assert not this.queued(mailable, callback), f"The unexpected [{_name(mailable)}] mailable was queued."

    def assertNothingQueued(this) -> None:
        names = ", ".join(type(item).__name__ for item in this.queuedMailables)
        assert not this.queuedMailables, f"The following mailables were queued unexpectedly: {names}"

    def assertQueuedCount(this, count: int) -> None:
        assert len(this.queuedMailables) == count, f"The total number of mailables queued was {len(this.queuedMailables)} instead of {count}."

    def assertNothingOutgoing(this) -> None:
        this.assertNothingSent()
        this.assertNothingQueued()

    def assertNotOutgoing(this, mailable: Any, callback: Callable[[Mailable], bool] | None = None) -> None:
        this.assertNotSent(mailable, callback)
        this.assertNotQueued(mailable, callback)

    def assertOutgoingCount(this, count: int) -> None:
        total = len(this.sentMailables) + len(this.queuedMailables)
        assert total == count, f"The total number of outgoing mailables was {total} instead of {count}."

    def assertSentTo(this, address: Any, mailable: Any | None = None) -> None:
        """Did anything (or one kind of mailable) go to this address, by to, cc or bcc?"""
        for item in this.sentMailables:
            if mailable is not None and not _matchesMailable(item, mailable):
                continue
            if item.hasTo(address) or item.hasCc(address) or item.hasBcc(address):
                return
        raise AssertionError(f"Nothing was sent to [{address}].")


@awaitable
class FakeMailer(Mailer):
    def __init__(this, fake: MailFake, name: str) -> None:
        super().__init__(name, ArrayTransport(), fake.manager.renderer)
        this.fake = fake

    def send(this, view: Any, data: dict[str, Any] | None = None, callback: Callable[[Message], Any] | None = None) -> SentMessage | None:
        if isinstance(view, Mailable):
            view.mailer(this.name)
            this.fake.recordSent(view)
            return None
        return super().send(view, data, callback)

    async def _sendAsync(this, view: Any, data: dict[str, Any] | None = None, callback: Callable[[Message], Any] | None = None) -> SentMessage | None:
        if isinstance(view, Mailable):
            with syncCode():  # the store answers in place
                return this.send(view)
        return await super()._sendAsync(view, data, callback)

    def queue(this, view: Any, queue: str | None = None) -> SentMessage | None:
        if isinstance(view, Mailable):
            view.mailer(this.name)
            this.fake.recordQueued(view)
            return None
        return super().send(view)

    def later(this, delay: Any, view: Any, queue: str | None = None) -> SentMessage | None:
        return this.queue(view, queue)

    async def _queueAsync(this, view: Any, queue: str | None = None) -> SentMessage | None:
        if isinstance(view, Mailable):
            with syncCode():  # the store answers in place
                return this.queue(view, queue)
        return await this._sendAsync(view)

    async def _laterAsync(this, delay: Any, view: Any, queue: str | None = None) -> SentMessage | None:
        return await this._queueAsync(view, queue)


def _matchesMailable(item: Mailable, wanted: Any) -> bool:
    if isinstance(wanted, type):
        return isinstance(item, wanted)
    if isinstance(wanted, str):
        return type(item).__name__ == wanted
    return item is wanted


def _name(mailable: Any) -> str:
    if isinstance(mailable, type):
        return mailable.__name__
    return mailable if isinstance(mailable, str) else type(mailable).__name__


@awaitable
class MailFacade:
    """`Mail` in application code. Class-level, like every Laravel facade."""

    manager = MailManager()

    @classmethod
    def mailer(cls, name: str | None = None) -> Mailer:
        return cls.manager.mailer(name)

    @classmethod
    def driver(cls, name: str | None = None) -> Mailer:
        return cls.manager.mailer(name)

    @classmethod
    def to(cls, users: Any, name: str | None = None) -> PendingMail:
        return cls.manager.mailer().to(users, name)

    @classmethod
    def cc(cls, users: Any, name: str | None = None) -> PendingMail:
        return cls.manager.mailer().cc(users, name)

    @classmethod
    def bcc(cls, users: Any, name: str | None = None) -> PendingMail:
        return cls.manager.mailer().bcc(users, name)

    @classmethod
    def send(cls, view: Any, data: dict[str, Any] | None = None, callback: Callable[[Message], Any] | None = None) -> SentMessage | None:
        if isinstance(view, Mailable) and view.mailerName():
            return cls.manager.mailer(view.mailerName()).send(view)
        return cls.manager.mailer().send(view, data, callback)

    @classmethod
    def sendNow(cls, view: Any, data: dict[str, Any] | None = None, callback: Callable[[Message], Any] | None = None) -> SentMessage | None:
        return cls.send(view, data, callback)

    @classmethod
    async def _sendAsync(cls, view: Any, data: dict[str, Any] | None = None, callback: Callable[[Message], Any] | None = None) -> SentMessage | None:
        if isinstance(view, Mailable) and view.mailerName():
            return await cls.manager.mailer(view.mailerName())._sendAsync(view)
        return await cls.manager.mailer()._sendAsync(view, data, callback)

    @classmethod
    async def _sendNowAsync(cls, view: Any, data: dict[str, Any] | None = None, callback: Callable[[Message], Any] | None = None) -> SentMessage | None:
        return await cls._sendAsync(view, data, callback)

    @classmethod
    async def _rawAsync(cls, text: str, callback: Callable[[Message], Any]) -> SentMessage | None:
        return await cls.manager.mailer()._rawAsync(text, callback)

    @classmethod
    async def _htmlAsync(cls, html: str, callback: Callable[[Message], Any]) -> SentMessage | None:
        return await cls.manager.mailer()._htmlAsync(html, callback)

    @classmethod
    async def _plainAsync(cls, view: str, data: dict[str, Any] | None = None, callback: Callable[[Message], Any] | None = None) -> SentMessage | None:
        return await cls.manager.mailer()._plainAsync(view, data, callback)

    @classmethod
    def queue(cls, view: Any, queue: str | None = None) -> SentMessage | None:
        if isinstance(view, Mailable) and view.mailerName():
            return cls.manager.mailer(view.mailerName()).queue(view, queue)
        return cls.manager.mailer().queue(view, queue)

    @classmethod
    def later(cls, delay: Any, view: Any, queue: str | None = None) -> SentMessage | None:
        return cls.manager.mailer().later(delay, view, queue)

    @classmethod
    async def _queueAsync(cls, view: Any, queue: str | None = None) -> SentMessage | None:
        if isinstance(view, Mailable) and view.mailerName():
            return await cls.manager.mailer(view.mailerName())._queueAsync(view, queue)
        return await cls.manager.mailer()._queueAsync(view, queue)

    @classmethod
    async def _laterAsync(cls, delay: Any, view: Any, queue: str | None = None) -> SentMessage | None:
        return await cls.manager.mailer()._laterAsync(delay, view, queue)

    @classmethod
    def raw(cls, text: str, callback: Callable[[Message], Any]) -> SentMessage | None:
        return cls.manager.mailer().raw(text, callback)

    @classmethod
    def html(cls, html: str, callback: Callable[[Message], Any]) -> SentMessage | None:
        return cls.manager.mailer().html(html, callback)

    @classmethod
    def plain(cls, view: str, data: dict[str, Any] | None = None, callback: Callable[[Message], Any] | None = None) -> SentMessage | None:
        return cls.manager.mailer().plain(view, data, callback)

    @classmethod
    def render(cls, view: Any, data: dict[str, Any] | None = None) -> str:
        return cls.manager.mailer().render(view, data)

    @classmethod
    def alwaysFrom(cls, address: str, name: str | None = None) -> None:
        cls.manager.mailer().alwaysFrom(address, name)

    @classmethod
    def alwaysReplyTo(cls, address: str, name: str | None = None) -> None:
        cls.manager.mailer().alwaysReplyTo(address, name)

    @classmethod
    def alwaysTo(cls, address: str, name: str | None = None) -> None:
        cls.manager.mailer().alwaysTo(address, name)

    @classmethod
    def extend(cls, transport: str, creator: Callable[[dict[str, Any]], Transport]) -> None:
        cls.manager.extend(transport, creator)

    @classmethod
    def getDefaultDriver(cls) -> str:
        return cls.manager.getDefaultDriver()

    @classmethod
    def setDefaultDriver(cls, name: str) -> None:
        cls.manager.setDefaultDriver(name)

    @classmethod
    def purge(cls, name: str | None = None) -> None:
        cls.manager.purge(name)

    @classmethod
    def markdown(cls) -> Markdown:
        return cls.manager.markdown

    @classmethod
    def renderer(cls) -> Renderer:
        return cls.manager.renderer

    @classmethod
    def sending(cls, listener: Callable[[Message, Mailable | None], Any]) -> None:
        """Called before every send; return False to stop the message."""
        cls.manager.mailer().sending.append(listener)

    @classmethod
    def sent(cls, listener: Callable[[SentMessage, Mailable | None], Any]) -> None:
        cls.manager.mailer().sent.append(listener)

    # Fake -------------------------------------------------------------------------------------------

    @classmethod
    def fake(cls) -> MailFake:
        return cls.manager.fake()

    @classmethod
    def restore(cls) -> None:
        cls.manager.restore()

    @classmethod
    def _fakeOrFail(cls) -> MailFake:
        fake = cls.manager._fake
        if fake is None:
            raise RuntimeError("Call Mail.fake() before asserting what was sent.")
        return fake

    @classmethod
    def assertSent(cls, mailable: Any, callback: Any = None) -> None:
        cls._fakeOrFail().assertSent(mailable, callback)

    @classmethod
    def assertNotSent(cls, mailable: Any, callback: Any = None) -> None:
        cls._fakeOrFail().assertNotSent(mailable, callback)

    @classmethod
    def assertNothingSent(cls) -> None:
        cls._fakeOrFail().assertNothingSent()

    @classmethod
    def assertSentCount(cls, count: int) -> None:
        cls._fakeOrFail().assertSentCount(count)

    @classmethod
    def assertSentTimes(cls, mailable: Any, times: int = 1) -> None:
        cls._fakeOrFail().assertSentTimes(mailable, times)

    @classmethod
    def assertQueued(cls, mailable: Any, callback: Any = None) -> None:
        cls._fakeOrFail().assertQueued(mailable, callback)

    @classmethod
    def assertNotQueued(cls, mailable: Any, callback: Any = None) -> None:
        cls._fakeOrFail().assertNotQueued(mailable, callback)

    @classmethod
    def assertNothingQueued(cls) -> None:
        cls._fakeOrFail().assertNothingQueued()

    @classmethod
    def assertQueuedCount(cls, count: int) -> None:
        cls._fakeOrFail().assertQueuedCount(count)

    @classmethod
    def assertNothingOutgoing(cls) -> None:
        cls._fakeOrFail().assertNothingOutgoing()

    @classmethod
    def assertNotOutgoing(cls, mailable: Any, callback: Any = None) -> None:
        cls._fakeOrFail().assertNotOutgoing(mailable, callback)

    @classmethod
    def assertOutgoingCount(cls, count: int) -> None:
        cls._fakeOrFail().assertOutgoingCount(count)

    @classmethod
    def assertSentTo(cls, address: Any, mailable: Any | None = None) -> None:
        cls._fakeOrFail().assertSentTo(address, mailable)

    @classmethod
    def sentMailables(cls, mailable: Any = None, callback: Callable[[Mailable], bool] | None = None) -> list[Mailable]:
        fake = cls._fakeOrFail()
        return fake.sent(mailable, callback) if mailable is not None else list(fake.sentMailables)

    @classmethod
    def queuedMailables(cls, mailable: Any = None, callback: Callable[[Mailable], bool] | None = None) -> list[Mailable]:
        fake = cls._fakeOrFail()
        return fake.queued(mailable, callback) if mailable is not None else list(fake.queuedMailables)


Mail = MailFacade

__all__ = ["Address", "Attachment", "Content", "Envelope", "FakeMailer", "Headers", "Mail", "MailFacade", "MailFake",
           "MailManager", "Mailer", "PendingMail", "Renderer"]
