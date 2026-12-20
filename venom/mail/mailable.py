"""Mailable: one email as a class, built the Laravel 9+ way (envelope / content / attachments)
or the classic way (build() with a fluent chain). Both can be mixed.

    Mail.to(user).send(OrderShipped(order))
    OrderShipped(order).render()           # the HTML, for a browser preview route
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Iterable

from venom.mail.mailables import Address, Attachment, Content, Envelope, Headers, normalizeAttachments
from venom.mail.message import Message, SentMessage
from venom.support.awaitable import awaitable

_RESERVED = {"mailer", "connection", "queue", "delay", "locale"}


@awaitable
class Mailable:
    # Class-level defaults a subclass may set instead of an envelope()
    subjectLine: str | None = None
    theme: str | None = None

    def __init__(this, *args: Any, **kwargs: Any) -> None:
        # Subclasses usually define their own __init__ and never call this one, so every piece of
        # build state is created lazily by _state(); the public attributes stay the view data.
        pass

    # Laravel 9+ style, overridden by subclasses ---------------------------------------------------

    def envelope(this) -> Envelope | None:
        return None

    def content(this) -> Content | None:
        return None

    def attachments(this) -> list[Any]:
        return []

    def headers(this) -> Headers | None:
        return None

    def build(this) -> Any:
        """The classic hook: `return this.subject('Hi').view('emails.hi')`."""
        return this

    # Build state ----------------------------------------------------------------------------------

    def _state(this) -> dict[str, Any]:
        state = this.__dict__.get("_mailableState")
        if state is None:
            state = {
                "from": None, "to": [], "cc": [], "bcc": [], "replyTo": [], "subject": None,
                "view": None, "textView": None, "markdown": None, "html": None, "viewData": {},
                "attachments": [], "callbacks": [], "mailer": None, "locale": None, "tags": [],
                "metadata": {}, "priority": None, "headers": {}, "messageId": None, "references": [],
                "theme": None,
            }
            this.__dict__["_mailableState"] = state
        return state

    # Fluent builders (the classic API) ------------------------------------------------------------

    def from_(this, address: Any, name: str | None = None) -> "Mailable":
        this._state()["from"] = Address(address, name) if name is not None else Address.parse(address)
        return this

    def to(this, address: Any, name: str | None = None) -> "Mailable":
        return this._addRecipients("to", address, name)

    def cc(this, address: Any, name: str | None = None) -> "Mailable":
        return this._addRecipients("cc", address, name)

    def bcc(this, address: Any, name: str | None = None) -> "Mailable":
        return this._addRecipients("bcc", address, name)

    def replyTo(this, address: Any, name: str | None = None) -> "Mailable":
        return this._addRecipients("replyTo", address, name)

    def _addRecipients(this, field: str, address: Any, name: str | None) -> "Mailable":
        current: list[Address] = this._state()[field]
        for item in Address.parseMany(address, name):
            if all(existing.email.lower() != item.email.lower() for existing in current):
                current.append(item)
        return this

    def subject(this, subject: str) -> "Mailable":
        this._state()["subject"] = subject
        return this

    def view(this, view: str, data: dict[str, Any] | None = None) -> "Mailable":
        this._state()["view"] = view
        this.with_(data or {})
        return this

    def text(this, textView: str, data: dict[str, Any] | None = None) -> "Mailable":
        this._state()["textView"] = textView
        this.with_(data or {})
        return this

    def markdown(this, view: str, data: dict[str, Any] | None = None) -> "Mailable":
        this._state()["markdown"] = view
        this.with_(data or {})
        return this

    def html(this, html: str) -> "Mailable":
        this._state()["html"] = html
        return this

    def with_(this, key: str | dict[str, Any], value: Any = None) -> "Mailable":
        if isinstance(key, dict):
            this._state()["viewData"].update(key)
        else:
            this._state()["viewData"][key] = value
        return this

    def attach(this, file: str | Path | Attachment, options: dict[str, str] | None = None, **named: str) -> "Mailable":
        options = {**(options or {}), **named}
        attachment = file if isinstance(file, Attachment) else Attachment.fromPath(file)
        if options.get("as_") or options.get("as"):
            attachment.as_(options.get("as_") or options["as"])
        if options.get("mime"):
            attachment.withMime(options["mime"])
        this._state()["attachments"].append(attachment)
        return this

    def attachMany(this, files: Iterable[Any]) -> "Mailable":
        for file in files:
            if isinstance(file, (str, Path, Attachment)):
                this.attach(file)
            elif isinstance(file, dict):
                this.attach(file["path"], {key: value for key, value in file.items() if key != "path"})
        return this

    def attachData(this, data: bytes | str, name: str, options: dict[str, str] | None = None, **named: str) -> "Mailable":
        options = {**(options or {}), **named}
        attachment = Attachment.fromData(data, name)
        if options.get("mime"):
            attachment.withMime(options["mime"])
        this._state()["attachments"].append(attachment)
        return this

    def attachFromStorage(this, path: str, name: str | None = None, options: dict[str, str] | None = None) -> "Mailable":
        attachment = Attachment.fromStorage(path)
        if name:
            attachment.as_(name)
        if options and options.get("mime"):
            attachment.withMime(options["mime"])
        this._state()["attachments"].append(attachment)
        return this

    def priority(this, level: int) -> "Mailable":
        this._state()["priority"] = level
        return this

    def tag(this, tag: str) -> "Mailable":
        this._state()["tags"].append(tag)
        return this

    def metadata(this, key: str, value: Any) -> "Mailable":
        this._state()["metadata"][key] = value
        return this

    def mailer(this, name: str) -> "Mailable":
        this._state()["mailer"] = name
        return this

    def locale(this, locale: str) -> "Mailable":
        this._state()["locale"] = locale
        return this

    def withMessage(this, callback: Callable[[Message], Any]) -> "Mailable":
        """Laravel's withSymfonyMessage: touch the Message right before it is sent."""
        this._state()["callbacks"].append(callback)
        return this

    def withTheme(this, theme: str) -> "Mailable":
        this._state()["theme"] = theme
        return this

    # What the mailer reads ------------------------------------------------------------------------

    def resolvedEnvelope(this) -> Envelope:
        """The envelope() merged with whatever the fluent chain and Mail.to() added."""
        this.build()
        envelope = this.envelope() or Envelope()
        state = this._state()
        merged = Envelope(
            from_=envelope.from_ or state["from"],
            subject=envelope.subject if envelope.subject is not None else (state["subject"] or this.subjectLine),
            tags=[*envelope.tags, *state["tags"]],
            metadata={**envelope.metadata, **state["metadata"]},
            using=envelope.using,
        )
        for field in ("to", "cc", "bcc", "replyTo"):
            combined: list[Address] = []
            for item in [*getattr(envelope, field), *state[field]]:
                if all(existing.email.lower() != item.email.lower() for existing in combined):
                    combined.append(item)
            setattr(merged, field, combined)
        if merged.subject is None:
            merged.subject = _subjectFromClassName(type(this).__name__)
        return merged

    def resolvedContent(this) -> Content:
        this.build()
        content = this.content() or Content()
        state = this._state()
        return Content(
            view=content.view or state["view"],
            html=content.html or state["html"],
            text=content.text or state["textView"],
            markdown=content.markdown or state["markdown"],
            htmlString=content.htmlString,
            with_={**state["viewData"], **content.with_},
        )

    def resolvedAttachments(this) -> list[Attachment]:
        this.build()
        return [*normalizeAttachments(this.attachments()), *this._state()["attachments"]]

    def resolvedHeaders(this) -> Headers:
        headers = this.headers() or Headers()
        state = this._state()
        return Headers(messageId=headers.messageId or state["messageId"], references=headers.references,
                       text={**headers.text, **state["headers"]})

    def viewData(this) -> dict[str, Any]:
        """Public attributes plus with_() data, as Laravel passes public properties to the view."""
        data = {key: value for key, value in vars(this).items()
                if not key.startswith("_") and key not in _RESERVED and not callable(value)}
        data.update(this.resolvedContent().with_)
        return data

    def resolvedTheme(this) -> str | None:
        return this._state()["theme"] or this.theme

    def mailerName(this) -> str | None:
        return this._state()["mailer"]

    def messageCallbacks(this) -> list[Callable[[Message], Any]]:
        return [*this._state()["callbacks"], *this.resolvedEnvelope().using]

    # Sending and rendering ------------------------------------------------------------------------

    def send(this, mailer: Any = None) -> SentMessage | None:
        from venom.mail import Mail

        target = mailer or Mail.mailer(this.mailerName())
        return target.send(this)

    async def _sendAsync(this, mailer: Any = None) -> SentMessage | None:
        from venom.mail import Mail

        target = mailer or Mail.mailer(this.mailerName())
        return await target._sendAsync(this)

    def queue(this, mailer: Any = None) -> SentMessage | None:
        """Onto the queue, as a SendQueuedMailable job. Mail.fake() records it as queued."""
        from venom.mail import Mail

        target = mailer or Mail.mailer(this.mailerName())
        return target.queue(this)

    def later(this, delay: Any, mailer: Any = None) -> SentMessage | None:
        from venom.mail import Mail

        target = mailer or Mail.mailer(this.mailerName())
        return target.later(delay, this)

    async def _queueAsync(this, mailer: Any = None) -> SentMessage | None:
        """`await OrderShipped(order).queue()`: onto the queue without blocking the event loop."""
        from venom.mail import Mail

        target = mailer or Mail.mailer(this.mailerName())
        return await target._queueAsync(this)

    async def _laterAsync(this, delay: Any, mailer: Any = None) -> SentMessage | None:
        from venom.mail import Mail

        target = mailer or Mail.mailer(this.mailerName())
        return await target._laterAsync(delay, this)

    def render(this) -> str:
        from venom.mail import Mail

        html, _text = Mail.renderer().renderContent(this, Message())
        return html or ""

    def renderText(this) -> str:
        from venom.mail import Mail

        _html, text = Mail.renderer().renderContent(this, Message())
        return text or ""

    # Testing --------------------------------------------------------------------------------------

    def hasTo(this, address: Any, name: str | None = None) -> bool:
        return this.resolvedEnvelope().hasTo(address, name)

    def hasCc(this, address: Any, name: str | None = None) -> bool:
        return this.resolvedEnvelope().hasCc(address, name)

    def hasBcc(this, address: Any, name: str | None = None) -> bool:
        return this.resolvedEnvelope().hasBcc(address, name)

    def hasReplyTo(this, address: Any, name: str | None = None) -> bool:
        return this.resolvedEnvelope().hasReplyTo(address, name)

    def hasFrom(this, address: Any, name: str | None = None) -> bool:
        return this.resolvedEnvelope().isFrom(address, name)

    def hasSubject(this, subject: str) -> bool:
        return this.resolvedEnvelope().subject == subject

    def hasTag(this, tag: str) -> bool:
        return this.resolvedEnvelope().hasTag(tag)

    def hasMetadata(this, key: str, value: Any) -> bool:
        return this.resolvedEnvelope().hasMetadata(key, value)

    def hasAttachment(this, file: str | Path | Attachment, options: dict[str, str] | None = None) -> bool:
        for attachment in this.resolvedAttachments():
            if isinstance(file, Attachment):
                if attachment is file or (attachment.name() == file.name() and attachment.mimeType() == file.mimeType()):
                    return True
            elif attachment.isPath(file):
                if options and options.get("as") and attachment.name() != options["as"]:
                    continue
                if options and options.get("mime") and attachment.mimeType() != options["mime"]:
                    continue
                return True
        return False

    def hasAttachedData(this, data: bytes | str, name: str, options: dict[str, str] | None = None) -> bool:
        wanted = data.encode("utf-8") if isinstance(data, str) else bytes(data)
        for attachment in this.resolvedAttachments():
            if attachment.path is None and attachment.name() == name and attachment.content() == wanted:
                if options and options.get("mime") and attachment.mimeType() != options["mime"]:
                    continue
                return True
        return False

    def hasAttachmentFromStorage(this, path: str, name: str | None = None) -> bool:
        from venom.support.project import basePath

        full = basePath() / "storage" / "app" / path
        return any(attachment.isPath(full) and (name is None or attachment.name() == name)
                   for attachment in this.resolvedAttachments())

    def assertHasTo(this, address: Any, name: str | None = None) -> "Mailable":
        assert this.hasTo(address, name), f"Did not see expected recipient [{address}] in email 'to' recipients."
        return this

    def assertHasCc(this, address: Any, name: str | None = None) -> "Mailable":
        assert this.hasCc(address, name), f"Did not see expected recipient [{address}] in email 'cc' recipients."
        return this

    def assertHasBcc(this, address: Any, name: str | None = None) -> "Mailable":
        assert this.hasBcc(address, name), f"Did not see expected recipient [{address}] in email 'bcc' recipients."
        return this

    def assertHasReplyTo(this, address: Any, name: str | None = None) -> "Mailable":
        assert this.hasReplyTo(address, name), f"Did not see expected address [{address}] as email 'reply to' recipient."
        return this

    def assertFrom(this, address: Any, name: str | None = None) -> "Mailable":
        assert this.hasFrom(address, name), f"Email was not from expected address [{address}]."
        return this

    def assertHasSubject(this, subject: str) -> "Mailable":
        assert this.hasSubject(subject), f"Did not see expected text [{subject}] in email subject."
        return this

    def assertHasTag(this, tag: str) -> "Mailable":
        assert this.hasTag(tag), f"Did not see expected tag [{tag}] in email tags."
        return this

    def assertHasMetadata(this, key: str, value: Any) -> "Mailable":
        assert this.hasMetadata(key, value), f"Did not see expected key [{key}] and value [{value}] in email metadata."
        return this

    def assertHasAttachment(this, file: str | Path | Attachment, options: dict[str, str] | None = None) -> "Mailable":
        assert this.hasAttachment(file, options), "Did not find the expected attachment."
        return this

    def assertHasAttachedData(this, data: bytes | str, name: str, options: dict[str, str] | None = None) -> "Mailable":
        assert this.hasAttachedData(data, name, options), "Did not find the expected attachment."
        return this

    def assertSeeInHtml(this, text: str, escape: bool = True) -> "Mailable":
        wanted = _escape(text) if escape else text
        html = this.render()
        assert wanted in html, f"Did not see expected text [{text}] within email body."
        return this

    def assertDontSeeInHtml(this, text: str, escape: bool = True) -> "Mailable":
        wanted = _escape(text) if escape else text
        assert wanted not in this.render(), f"Saw unexpected text [{text}] within email body."
        return this

    def assertSeeInOrderInHtml(this, strings: list[str], escape: bool = True) -> "Mailable":
        html = this.render()
        position = 0
        for text in strings:
            wanted = _escape(text) if escape else text
            found = html.find(wanted, position)
            assert found >= 0, f"Did not see expected text [{text}] within email body, in the given order."
            position = found + len(wanted)
        return this

    def assertSeeInText(this, text: str) -> "Mailable":
        assert text in this.renderText(), f"Did not see expected text [{text}] within text email body."
        return this

    def assertDontSeeInText(this, text: str) -> "Mailable":
        assert text not in this.renderText(), f"Saw unexpected text [{text}] within text email body."
        return this

    def assertSeeInOrderInText(this, strings: list[str]) -> "Mailable":
        body = this.renderText()
        position = 0
        for text in strings:
            found = body.find(text, position)
            assert found >= 0, f"Did not see expected text [{text}] within text email body, in the given order."
            position = found + len(text)
        return this


def _subjectFromClassName(name: str) -> str:
    """OrderShipped -> "Order Shipped", as Laravel does when no subject is given."""
    import re

    words = re.sub(r"(?<!^)(?=[A-Z])", " ", name).strip()
    return words


def _escape(text: str) -> str:
    import html

    return html.escape(text, quote=True).replace("&#x27;", "&#039;")
