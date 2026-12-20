"""Transports: how a message leaves the application.

Laravel's set is here (smtp, sendmail, log, array, failover, roundrobin, ses, mailgun, postmark,
resend), and your own engine plugs in with `Mail.extend('name', lambda config: MyTransport(config))`.
A transport is one method:

    class CarrierPigeon(Transport):
        def send(this, message):
            ...                                   # message.toBytes(), message.recipients()
            return SentMessage(message, 'pigeon-1')

The HTTP transports go through `sendHttp(request)` so tests can replace it without a network.

Every transport also has `send(message)` for async code. SMTP talks to the server through
aiosmtplib when it is installed (`venom install:async`); every other transport, and SMTP without
aiosmtplib, runs its send() on a worker thread, so the event loop is never held up.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import json
import smtplib
import ssl
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable

from venom.mail.message import Message, SentMessage
from venom.support.asynchronous import isAsync, runSync
from venom.support.awaitable import awaitable, syncCode


class TransportException(RuntimeError):
    """A transport could not deliver. The failover transport catches these and tries the next one."""


@awaitable
class Transport:
    name = "transport"

    def send(this, message: Message) -> SentMessage:
        raise NotImplementedError

    async def _sendAsync(this, message: Message) -> SentMessage:
        """send() for async code. A transport with an async client overrides this; the rest run send()
        on a worker thread."""
        return await runSync(this.send, message)

    def __str__(this) -> str:
        return this.name


async def _sendWithTransportAsync(transport: Any, message: Message) -> SentMessage:
    """transport.send(message), or for a transport of your own that is not a Transport, its
    send() on a worker thread."""
    sendAsync = getattr(transport, "_sendAsync", None)
    if sendAsync is not None:
        return await sendAsync(message)
    if isAsync(transport.send):              # a transport of your own written as `async def send`
        return await transport.send(message)
    return await runSync(transport.send, message)


# HTTP plumbing ----------------------------------------------------------------------------------------

class HttpRequest:
    def __init__(this, method: str, url: str, headers: dict[str, str], body: bytes) -> None:
        this.method = method
        this.url = url
        this.headers = headers
        this.body = body

    def json(this) -> Any:
        return json.loads(this.body.decode("utf-8"))


class HttpResponse:
    def __init__(this, status: int, body: bytes, headers: dict[str, str] | None = None) -> None:
        this.status = status
        this.body = body
        this.headers = headers or {}

    def json(this) -> Any:
        try:
            return json.loads(this.body.decode("utf-8") or "null")
        except ValueError:
            return None

    def text(this) -> str:
        return this.body.decode("utf-8", errors="replace")


def _defaultSendHttp(request: HttpRequest) -> HttpResponse:
    outgoing = urllib.request.Request(request.url, data=request.body, method=request.method, headers=request.headers)
    try:
        with urllib.request.urlopen(outgoing, timeout=30) as response:
            return HttpResponse(response.status, response.read(), dict(response.headers))
    except urllib.error.HTTPError as error:
        return HttpResponse(error.code, error.read(), dict(error.headers or {}))
    except urllib.error.URLError as error:
        raise TransportException(f"Could not reach {request.url}: {error.reason}") from error


sendHttp: Callable[[HttpRequest], HttpResponse] = _defaultSendHttp


def _post(url: str, headers: dict[str, str], body: bytes) -> HttpResponse:
    return sendHttp(HttpRequest("POST", url, headers, body))


def _failed(service: str, response: HttpResponse) -> TransportException:
    return TransportException(f"{service} rejected the message ({response.status}): {response.text()[:500]}")


# SMTP -------------------------------------------------------------------------------------------------

@awaitable
class SmtpTransport(Transport):
    name = "smtp"

    def __init__(this, config: dict[str, Any]) -> None:
        this.host = str(config.get("host") or "127.0.0.1")
        this.port = int(config.get("port") or 25)
        this.encryption = (config.get("encryption") or config.get("scheme") or "").lower() or None
        this.username = config.get("username")
        this.password = config.get("password")
        this.timeout = float(config.get("timeout") or 30)
        this.localDomain = config.get("local_domain")
        this.verifyPeer = config.get("verify_peer", True)
        if this.encryption is None and this.port == 465:
            this.encryption = "ssl"
        if this.encryption in ("smtps",):
            this.encryption = "ssl"

    def _sslContext(this) -> ssl.SSLContext:
        context = ssl.create_default_context()
        if not this.verifyPeer:
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
        return context

    def _recipients(this, message: Message) -> list[str]:
        recipients = [address.email for address in message.recipients()]
        if not recipients:
            raise TransportException("The message has no recipients.")
        return recipients

    def _failure(this, error: BaseException) -> TransportException:
        return TransportException(f"SMTP delivery through {this.host}:{this.port} failed: {error}")

    def send(this, message: Message) -> SentMessage:
        recipients = this._recipients(message)
        try:
            if this.encryption == "ssl":
                client = smtplib.SMTP_SSL(this.host, this.port, timeout=this.timeout, context=this._sslContext(),
                                          local_hostname=this.localDomain)
            else:
                client = smtplib.SMTP(this.host, this.port, timeout=this.timeout, local_hostname=this.localDomain)
            with client:
                client.ehlo_or_helo_if_needed()
                if this.encryption == "tls" or (this.encryption is None and client.has_extn("starttls")):
                    client.starttls(context=this._sslContext())
                    client.ehlo()
                if this.username:
                    client.login(str(this.username), str(this.password or ""))
                client.sendmail(message.envelopeSender() or "", recipients, message.toBytes())
        except (smtplib.SMTPException, OSError) as error:
            raise this._failure(error) from error
        return SentMessage(message)

    async def _sendAsync(this, message: Message) -> SentMessage:
        """On the event loop through aiosmtplib, with the same encryption rules as send(): ssl from the
        start, tls by STARTTLS, and STARTTLS whenever the server offers it when nothing is set.
        Without aiosmtplib, send() runs on a worker thread instead."""
        try:
            import aiosmtplib  # type: ignore[import-not-found]
        except ImportError:
            return await super()._sendAsync(message)
        recipients = this._recipients(message)
        try:
            await aiosmtplib.send(
                message.toBytes(), sender=message.envelopeSender() or "", recipients=recipients,
                hostname=this.host, port=this.port, timeout=this.timeout, local_hostname=this.localDomain,
                use_tls=this.encryption == "ssl", start_tls=True if this.encryption == "tls" else (False if this.encryption == "ssl" else None),
                tls_context=this._sslContext(),
                username=str(this.username) if this.username else None,
                password=str(this.password or "") if this.username else None,
            )
        except (getattr(aiosmtplib, "SMTPException", OSError), OSError) as error:
            raise this._failure(error) from error
        return SentMessage(message)


# Sendmail ---------------------------------------------------------------------------------------------

class SendmailTransport(Transport):
    name = "sendmail"

    def __init__(this, config: dict[str, Any]) -> None:
        this.command = str(config.get("path") or "/usr/sbin/sendmail -bs")
        # `-bs` speaks SMTP on stdin, which is Symfony's default; `-t -i` is simpler and what we run
        if "-bs" in this.command:
            this.command = this.command.replace("-bs", "-t -i")

    def send(this, message: Message) -> SentMessage:
        arguments = this.command.split()
        sender = message.envelopeSender()
        if sender and "-f" not in arguments:
            arguments += ["-f", sender]
        try:
            completed = subprocess.run(arguments, input=message.toBytes(), capture_output=True, timeout=60)
        except (OSError, subprocess.SubprocessError) as error:
            raise TransportException(f"Could not run sendmail ({this.command}): {error}") from error
        if completed.returncode != 0:
            raise TransportException(f"sendmail exited with {completed.returncode}: {completed.stderr.decode(errors='replace')}")
        return SentMessage(message)


# Log --------------------------------------------------------------------------------------------------

class LogTransport(Transport):
    """Writes the whole message to a log channel, the default for a new project so nothing leaves a laptop."""

    name = "log"

    def __init__(this, config: dict[str, Any]) -> None:
        this.channel = config.get("channel")
        this.path = config.get("path")

    def send(this, message: Message) -> SentMessage:
        from venom.log import Log

        text = message.toString()
        if this.path:
            Log.build({"driver": "single", "path": this.path}).debug(text)
        else:
            Log.channel(this.channel).debug(text)
        return SentMessage(message)


# Array ------------------------------------------------------------------------------------------------

@awaitable
class ArrayTransport(Transport):
    """Keeps every message in memory, for tests: `Mail.mailer('array').transport().messages()`."""

    name = "array"

    def __init__(this, config: dict[str, Any] | None = None) -> None:
        this._messages: list[Message] = []

    def send(this, message: Message) -> SentMessage:
        this._messages.append(message)
        return SentMessage(message)

    async def _sendAsync(this, message: Message) -> SentMessage:
        with syncCode():  # the store answers in place
            return this.send(message)

    def messages(this) -> list[Message]:
        return list(this._messages)

    def flush(this) -> None:
        this._messages.clear()


# Failover and round robin -----------------------------------------------------------------------------

@awaitable
class FailoverTransport(Transport):
    name = "failover"

    def __init__(this, transports: list[Transport], retryAfter: int = 60) -> None:
        this.transports = list(transports)
        this.retryAfter = retryAfter
        this._deadUntil: dict[int, float] = {}

    def _candidates(this) -> list[tuple[int, Transport]]:
        """The transports to try, in order, leaving out the ones that failed recently."""
        now = time.monotonic()
        return [(position, transport) for position, transport in enumerate(this.transports) if this._deadUntil.get(position, 0) <= now]

    def _markFailed(this, position: int, transport: Transport, error: BaseException, errors: list[str]) -> None:
        errors.append(f"{transport}: {error}")
        this._deadUntil[position] = time.monotonic() + this.retryAfter

    def send(this, message: Message) -> SentMessage:
        errors: list[str] = []
        for position, transport in this._candidates():
            try:
                return transport.send(message)
            except Exception as error:  # noqa: BLE001  (any failure means "try the next one")
                this._markFailed(position, transport, error, errors)
        raise TransportException("All mailers failed. " + " | ".join(errors))

    async def _sendAsync(this, message: Message) -> SentMessage:
        errors: list[str] = []
        for position, transport in this._candidates():
            try:
                return await _sendWithTransportAsync(transport, message)
            except Exception as error:  # noqa: BLE001
                this._markFailed(position, transport, error, errors)
        raise TransportException("All mailers failed. " + " | ".join(errors))


@awaitable
class RoundRobinTransport(Transport):
    name = "roundrobin"

    def __init__(this, transports: list[Transport], retryAfter: int = 60) -> None:
        this.transports = list(transports)
        this.retryAfter = retryAfter
        this._cursor = -1
        this._deadUntil: dict[int, float] = {}

    def _nextCandidates(this):
        """Each transport once, starting after the last one used, leaving out the ones that failed recently."""
        now = time.monotonic()
        for _attempt in range(len(this.transports)):
            this._cursor = (this._cursor + 1) % len(this.transports)
            if this._deadUntil.get(this._cursor, 0) > now:
                continue
            yield this._cursor, this.transports[this._cursor]

    def _markFailed(this, position: int, transport: Transport, error: BaseException, errors: list[str]) -> None:
        errors.append(f"{transport}: {error}")
        this._deadUntil[position] = time.monotonic() + this.retryAfter

    def send(this, message: Message) -> SentMessage:
        errors: list[str] = []
        for position, transport in this._nextCandidates():
            try:
                return transport.send(message)
            except Exception as error:  # noqa: BLE001
                this._markFailed(position, transport, error, errors)
        raise TransportException("All mailers failed. " + " | ".join(errors))

    async def _sendAsync(this, message: Message) -> SentMessage:
        errors: list[str] = []
        for position, transport in this._nextCandidates():
            try:
                return await _sendWithTransportAsync(transport, message)
            except Exception as error:  # noqa: BLE001
                this._markFailed(position, transport, error, errors)
        raise TransportException("All mailers failed. " + " | ".join(errors))


# Amazon SES (v2 API, SigV4 signed by hand, no SDK) ----------------------------------------------------

class SesTransport(Transport):
    name = "ses"

    def __init__(this, config: dict[str, Any]) -> None:
        this.key = str(config.get("key") or "")
        this.secret = str(config.get("secret") or "")
        this.token = config.get("token")
        this.region = str(config.get("region") or "us-east-1")
        this.options = dict(config.get("options") or {})
        this.endpoint = config.get("endpoint") or f"https://email.{this.region}.amazonaws.com"

    def send(this, message: Message) -> SentMessage:
        payload: dict[str, Any] = {
            "Content": {"Raw": {"Data": base64.b64encode(message.toBytes()).decode("ascii")}},
            "Destination": {"ToAddresses": [address.email for address in message.recipients()]},
        }
        sender = message.envelopeSender()
        if sender:
            payload["FromEmailAddress"] = message.getFrom().toString() if message.getFrom() else sender
        if message.getTags() or message.getMetadata():
            payload["EmailTags"] = [{"Name": "tag", "Value": tag} for tag in message.getTags()] +                 [{"Name": key, "Value": value} for key, value in message.getMetadata().items()]
        payload.update(this.options)
        body = json.dumps(payload).encode("utf-8")
        url = f"{this.endpoint.rstrip('/')}/v2/email/outbound-emails"
        headers = this._signedHeaders("POST", url, body)
        response = _post(url, headers, body)
        if response.status >= 300:
            raise _failed("Amazon SES", response)
        data = response.json() or {}
        return SentMessage(message, data.get("MessageId"))

    def _signedHeaders(this, method: str, url: str, body: bytes) -> dict[str, str]:
        parsed = urllib.parse.urlparse(url)
        now = dt.datetime.now(dt.timezone.utc)
        amzDate = now.strftime("%Y%m%dT%H%M%SZ")
        dateStamp = now.strftime("%Y%m%d")
        payloadHash = hashlib.sha256(body).hexdigest()
        headers = {"content-type": "application/json", "host": parsed.netloc, "x-amz-date": amzDate,
                   "x-amz-content-sha256": payloadHash}
        if this.token:
            headers["x-amz-security-token"] = str(this.token)
        signedHeaderNames = ";".join(sorted(headers))
        canonicalHeaders = "".join(f"{name}:{headers[name].strip()}\n" for name in sorted(headers))
        canonicalRequest = "\n".join([method, parsed.path or "/", parsed.query, canonicalHeaders, signedHeaderNames, payloadHash])
        scope = f"{dateStamp}/{this.region}/ses/aws4_request"
        stringToSign = "\n".join(["AWS4-HMAC-SHA256", amzDate, scope, hashlib.sha256(canonicalRequest.encode()).hexdigest()])
        signingKey = _sign(_sign(_sign(_sign(("AWS4" + this.secret).encode(), dateStamp), this.region), "ses"), "aws4_request")
        signature = hmac.new(signingKey, stringToSign.encode(), hashlib.sha256).hexdigest()
        authorization = (f"AWS4-HMAC-SHA256 Credential={this.key}/{scope}, SignedHeaders={signedHeaderNames}, "
                         f"Signature={signature}")
        return {**{name: value for name, value in headers.items() if name != "host"}, "Authorization": authorization}


def _sign(key: bytes, text: str) -> bytes:
    return hmac.new(key, text.encode("utf-8"), hashlib.sha256).digest()


# Mailgun ----------------------------------------------------------------------------------------------

class MailgunTransport(Transport):
    name = "mailgun"

    def __init__(this, config: dict[str, Any]) -> None:
        this.domain = str(config.get("domain") or "")
        this.secret = str(config.get("secret") or "")
        this.endpoint = str(config.get("endpoint") or "api.mailgun.net")
        this.scheme = str(config.get("scheme") or "https")

    def send(this, message: Message) -> SentMessage:
        boundary = f"venom{uuid.uuid4().hex}"
        fields: list[tuple[str, str]] = [("to", address.toString()) for address in message.recipients()]
        for tag in message.getTags():
            fields.append(("o:tag", tag))
        for key, value in message.getMetadata().items():
            fields.append((f"v:{key}", value))
        for name, value in message.getHeaders().items():
            if name.lower().startswith("x-mailgun-"):
                fields.append((name.lower().removeprefix("x-mailgun-").replace("-", ":"), value))
        body = b""
        for name, value in fields:
            body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n").encode("utf-8")
        body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"message\"; filename=\"message.mime\"\r\n"
                 f"Content-Type: message/rfc822\r\n\r\n").encode("utf-8") + message.toBytes() + f"\r\n--{boundary}--\r\n".encode()
        credentials = base64.b64encode(f"api:{this.secret}".encode()).decode("ascii")
        url = f"{this.scheme}://{this.endpoint}/v3/{this.domain}/messages.mime"
        response = _post(url, {"Authorization": f"Basic {credentials}", "Content-Type": f"multipart/form-data; boundary={boundary}"}, body)
        if response.status >= 300:
            raise _failed("Mailgun", response)
        data = response.json() or {}
        return SentMessage(message, str(data.get("id") or "").strip("<>") or None)


# Postmark ---------------------------------------------------------------------------------------------

class PostmarkTransport(Transport):
    name = "postmark"

    def __init__(this, config: dict[str, Any]) -> None:
        this.token = str(config.get("token") or "")
        this.messageStream = config.get("message_stream_id") or config.get("message_stream")
        this.endpoint = str(config.get("endpoint") or "https://api.postmarkapp.com")

    def send(this, message: Message) -> SentMessage:
        payload: dict[str, Any] = {
            "From": message.getFrom().toString() if message.getFrom() else "",
            "To": ", ".join(address.toString() for address in message.getTo()),
            "Subject": message.getSubject(),
        }
        if message.getCc():
            payload["Cc"] = ", ".join(address.toString() for address in message.getCc())
        if message.getBcc():
            payload["Bcc"] = ", ".join(address.toString() for address in message.getBcc())
        if message.getReplyTo():
            payload["ReplyTo"] = ", ".join(address.toString() for address in message.getReplyTo())
        if message.getHtmlBody() is not None:
            payload["HtmlBody"] = message.getHtmlBody()
        if message.getTextBody() is not None:
            payload["TextBody"] = message.getTextBody()
        if message.getTags():
            payload["Tag"] = message.getTags()[0]   # Postmark allows one tag per message
        if message.getMetadata():
            payload["Metadata"] = message.getMetadata()
        if message.getHeaders():
            payload["Headers"] = [{"Name": name, "Value": value} for name, value in message.getHeaders().items()]
        attachments = []
        for attachment in message.getAttachments():
            attachments.append({"Name": attachment.name(), "ContentType": attachment.mimeType(),
                                "Content": base64.b64encode(attachment.content()).decode("ascii")})
        for attachment, cid in message.getEmbedded():
            attachments.append({"Name": attachment.name(), "ContentType": attachment.mimeType(),
                                "Content": base64.b64encode(attachment.content()).decode("ascii"), "ContentID": f"cid:{cid}"})
        if attachments:
            payload["Attachments"] = attachments
        if this.messageStream:
            payload["MessageStream"] = this.messageStream
        response = _post(f"{this.endpoint.rstrip('/')}/email",
                         {"Accept": "application/json", "Content-Type": "application/json", "X-Postmark-Server-Token": this.token},
                         json.dumps(payload).encode("utf-8"))
        if response.status >= 300:
            raise _failed("Postmark", response)
        data = response.json() or {}
        return SentMessage(message, data.get("MessageID"))


# Resend -----------------------------------------------------------------------------------------------

class ResendTransport(Transport):
    name = "resend"

    def __init__(this, config: dict[str, Any]) -> None:
        this.key = str(config.get("key") or "")
        this.endpoint = str(config.get("endpoint") or "https://api.resend.com")

    def send(this, message: Message) -> SentMessage:
        payload: dict[str, Any] = {
            "from": message.getFrom().toString() if message.getFrom() else "",
            "to": [address.toString() for address in message.getTo()],
            "subject": message.getSubject(),
        }
        if message.getCc():
            payload["cc"] = [address.toString() for address in message.getCc()]
        if message.getBcc():
            payload["bcc"] = [address.toString() for address in message.getBcc()]
        if message.getReplyTo():
            payload["reply_to"] = [address.toString() for address in message.getReplyTo()]
        if message.getHtmlBody() is not None:
            payload["html"] = message.getHtmlBody()
        if message.getTextBody() is not None:
            payload["text"] = message.getTextBody()
        tags = [{"name": "tag", "value": tag} for tag in message.getTags()]
        tags += [{"name": key, "value": value} for key, value in message.getMetadata().items()]
        if tags:
            payload["tags"] = tags
        if message.getHeaders():
            payload["headers"] = message.getHeaders()
        attachments = [{"filename": attachment.name(), "content": base64.b64encode(attachment.content()).decode("ascii")}
                       for attachment in message.getAttachments()]
        for attachment, cid in message.getEmbedded():
            attachments.append({"filename": attachment.name(), "content": base64.b64encode(attachment.content()).decode("ascii"),
                                "content_id": cid})
        if attachments:
            payload["attachments"] = attachments
        response = _post(f"{this.endpoint.rstrip('/')}/emails",
                         {"Authorization": f"Bearer {this.key}", "Content-Type": "application/json"},
                         json.dumps(payload).encode("utf-8"))
        if response.status >= 300:
            raise _failed("Resend", response)
        data = response.json() or {}
        return SentMessage(message, data.get("id"))
