"""The HTTP client, Laravel's way, on urllib (httpx when it is installed).

    response = Http.get('https://api.example.com/users', {'page': 2})
    response.json()['data']
    Http.withToken(token).acceptJson().post(url, {'name': 'Ada'})
    Http.retry(3, 100).timeout(5).get(url).throw()
    Http.pool(lambda pool: [pool.as_('first').get(a), pool.as_('second').get(b)])

    Http.fake({'github.com/*': Http.response({'ok': True}, 200)})
    Http.assertSent(lambda request: request.url().startswith('https://github.com'))

Async code awaits the same calls with Async on the verb, sent on httpx.AsyncClient:

    response = await Http.withToken(token).timeout(5).get(url)
    results = await Http.pool(lambda pool: [pool.as_('first').get(a), pool.as_('second').get(b)])
"""

from __future__ import annotations

import base64
import fnmatch
import inspect
import json as jsonModule
import mimetypes
import os
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable, Iterable, NoReturn
from venom.support.awaitable import awaitable


class RequestException(RuntimeError):
    """A client or server error response, raised by throw(), throwIf() and the retry loop."""

    def __init__(this, response: "Response") -> None:
        this.response = response
        super().__init__(f"HTTP request returned status code {response.status()}: {response.body()[:200]}")


class ConnectionException(RuntimeError):
    """The server could not be reached, or the request timed out."""


class HttpClientException(RuntimeError):
    pass


class StrayRequestException(HttpClientException):
    pass


class Request:
    """What went (or would go) over the wire; what fakes and assertions inspect."""

    def __init__(this, method: str, url: str, headers: dict[str, str], body: bytes, data: Any = None, files: list[dict] | None = None) -> None:
        this.methodName = method.upper()
        this.urlText = url
        this.headersMap = dict(headers)
        this.bodyBytes = body
        this.dataValue = data
        this.filesList = files or []

    def method(this) -> str:
        return this.methodName

    def url(this) -> str:
        return this.urlText

    def headers(this) -> dict[str, str]:
        return dict(this.headersMap)

    def header(this, key: str) -> str | None:
        for name, value in this.headersMap.items():
            if name.lower() == key.lower():
                return value
        return None

    def hasHeader(this, key: str, value: Any = None) -> bool:
        found = this.header(key)
        if found is None:
            return False
        if value is None:
            return True
        wanted = value if isinstance(value, (list, tuple)) else [value]
        return any(str(candidate) == found for candidate in wanted)

    def hasHeaders(this, headers: dict[str, Any] | Iterable[str]) -> bool:
        if isinstance(headers, dict):
            return all(this.hasHeader(key, value) for key, value in headers.items())
        return all(this.hasHeader(key) for key in headers)

    def body(this) -> str:
        return this.bodyBytes.decode("utf-8", errors="replace")

    def data(this) -> Any:
        if this.dataValue is not None:
            return this.dataValue
        if this.isJson():
            try:
                return jsonModule.loads(this.body() or "null")
            except ValueError:
                return {}
        if this.isForm():
            return {key: values[0] if len(values) == 1 else values for key, values in urllib.parse.parse_qs(this.body()).items()}
        return this.body()

    def isForm(this) -> bool:
        return "application/x-www-form-urlencoded" in (this.header("Content-Type") or "")

    def isJson(this) -> bool:
        return "application/json" in (this.header("Content-Type") or "")

    def isMultipart(this) -> bool:
        return "multipart/form-data" in (this.header("Content-Type") or "")

    def hasFile(this, name: str, value: Any = None, filename: str | None = None) -> bool:
        for file in this.filesList:
            if file["name"] != name:
                continue
            if value is not None and file["contents"] != (value.encode() if isinstance(value, str) else value):
                continue
            if filename is not None and file.get("filename") != filename:
                continue
            return True
        return False

    def __getitem__(this, key: str) -> Any:
        data = this.data()
        return data[key] if isinstance(data, dict) else None

    def __contains__(this, key: str) -> bool:
        data = this.data()
        return isinstance(data, dict) and key in data


class Response:
    def __init__(this, status: int, body: bytes, headers: dict[str, str] | None = None, request: Request | None = None) -> None:
        this.statusCode = status
        this.bodyBytes = body
        this.headersMap = {key: value for key, value in (headers or {}).items()}
        this.request = request
        this.cookiesMap: dict[str, str] = {}
        this._decoded: Any = None
        this._decodedDone = False
        for name, value in this.headersMap.items():
            if name.lower() == "set-cookie":
                for cookie in value.split("\n"):
                    pair = cookie.split(";", 1)[0]
                    if "=" in pair:
                        key, cookieValue = pair.split("=", 1)
                        this.cookiesMap[key.strip()] = cookieValue.strip()

    # Body ---------------------------------------------------------------------------------------------

    def body(this) -> str:
        return this.bodyBytes.decode("utf-8", errors="replace")

    def text(this) -> str:
        return this.body()

    def content(this) -> bytes:
        return this.bodyBytes

    def json(this, key: str | None = None, default: Any = None) -> Any:
        if not this._decodedDone:
            try:
                this._decoded = jsonModule.loads(this.body() or "null")
            except ValueError:
                this._decoded = None
            this._decodedDone = True
        if key is None:
            return this._decoded
        from venom.support.arr import data_get

        return data_get(this._decoded, key, default)

    def object(this) -> Any:
        return this.json()

    def collect(this, key: str | None = None) -> Any:
        from venom.support.collection import Collection

        value = this.json(key)
        return Collection(value if isinstance(value, (list, dict)) else [])

    def fluent(this, key: str | None = None) -> Any:
        return this.json(key)

    def __getitem__(this, key: str) -> Any:
        return this.json(key)

    def __contains__(this, key: str) -> bool:
        data = this.json()
        return isinstance(data, dict) and key in data

    def __str__(this) -> str:
        return this.body()

    def __bool__(this) -> bool:
        return True

    # Status -------------------------------------------------------------------------------------------

    def status(this) -> int:
        return this.statusCode

    def reason(this) -> str:
        import http

        try:
            return http.HTTPStatus(this.statusCode).phrase
        except ValueError:
            return ""

    def successful(this) -> bool:
        return 200 <= this.statusCode < 300

    def ok(this) -> bool:
        return this.statusCode == 200

    def created(this) -> bool:
        return this.statusCode == 201

    def accepted(this) -> bool:
        return this.statusCode == 202

    def noContent(this) -> bool:
        return this.statusCode == 204 and this.bodyBytes == b""

    def movedPermanently(this) -> bool:
        return this.statusCode == 301

    def found(this) -> bool:
        return this.statusCode == 302

    def redirect(this) -> bool:
        return 300 <= this.statusCode < 400

    def badRequest(this) -> bool:
        return this.statusCode == 400

    def unauthorized(this) -> bool:
        return this.statusCode == 401

    def paymentRequired(this) -> bool:
        return this.statusCode == 402

    def forbidden(this) -> bool:
        return this.statusCode == 403

    def notFound(this) -> bool:
        return this.statusCode == 404

    def requestTimeout(this) -> bool:
        return this.statusCode == 408

    def conflict(this) -> bool:
        return this.statusCode == 409

    def unprocessableEntity(this) -> bool:
        return this.statusCode == 422

    def unprocessableContent(this) -> bool:
        return this.statusCode == 422

    def tooManyRequests(this) -> bool:
        return this.statusCode == 429

    def clientError(this) -> bool:
        return 400 <= this.statusCode < 500

    def serverError(this) -> bool:
        return this.statusCode >= 500

    def failed(this) -> bool:
        return this.clientError() or this.serverError()

    # Headers and cookies ------------------------------------------------------------------------------

    def header(this, key: str) -> str:
        for name, value in this.headersMap.items():
            if name.lower() == key.lower():
                return value
        return ""

    def headers(this) -> dict[str, str]:
        return dict(this.headersMap)

    def hasHeader(this, key: str) -> bool:
        return any(name.lower() == key.lower() for name in this.headersMap)

    def cookies(this) -> dict[str, str]:
        return dict(this.cookiesMap)

    def effectiveUri(this) -> str | None:
        return this.request.url() if this.request else None

    # Errors -------------------------------------------------------------------------------------------

    def toException(this) -> RequestException | None:
        return RequestException(this) if this.failed() else None

    def throw(this, callback: Callable[["Response", RequestException], Any] | None = None) -> "Response":
        error = this.toException()
        if error is not None:
            if callback is not None:
                callback(this, error)
            raise error
        return this

    def throwIf(this, condition: Any, callback: Callable | None = None) -> "Response":
        decided = condition(this) if callable(condition) else condition
        return this.throw(callback) if decided else this

    def throwUnless(this, condition: Any, callback: Callable | None = None) -> "Response":
        decided = condition(this) if callable(condition) else condition
        return this if decided else this.throw(callback)

    def throwIfStatus(this, status: int | Callable[[int], bool]) -> "Response":
        matched = status(this.statusCode) if callable(status) else this.statusCode == status
        if matched:
            raise RequestException(this)
        return this

    def throwUnlessStatus(this, status: int | Callable[[int], bool]) -> "Response":
        matched = status(this.statusCode) if callable(status) else this.statusCode == status
        if not matched:
            raise RequestException(this)
        return this

    def throwIfClientError(this) -> "Response":
        return this.throw() if this.clientError() else this

    def throwIfServerError(this) -> "Response":
        return this.throw() if this.serverError() else this

    def onError(this, callback: Callable[["Response"], Any]) -> "Response":
        if this.failed():
            callback(this)
        return this


@awaitable
class PendingRequest:
    """Every option Http.<option>() sets, then the verb that sends it."""

    def __init__(this, factory: "Factory") -> None:
        this.factory = factory
        this.baseUrlText = ""
        this.headersMap: dict[str, str] = {}
        this.queryParameters: dict[str, Any] = {}
        this.bodyFormat = "json"
        this.pendingBody: Any = None
        this.pendingFiles: list[dict] = []
        this.timeoutSeconds: float = 30
        this.connectTimeoutSeconds: float | None = None
        this.retryTimes = 1
        this.retryDelay: int | Callable[[int, BaseException], int] = 0
        this.retryWhen: Callable[[BaseException, "PendingRequest"], bool] | None = None
        this.retryThrow = True
        this.verifyTls: bool | str = True
        this.followRedirects = True
        this.redirectLimit = 5
        this.digestAuth: tuple[str, str] | None = None
        this.throwOnFailure = False
        this.throwCallback: Callable | None = None
        this.beforeSendingCallbacks: list[Callable] = []
        this.middlewareList: list[Callable] = []
        this.userAgentText: str | None = None
        this.cookiesMap: dict[str, str] = {}
        this.proxyUrl: str | None = None
        this.asyncMode = False
        this.sink: str | None = None
        this.preventStray = False
        this.optionsMap: dict[str, Any] = {}
        this.stubCallbacks: list[Callable] = []

    # Options ------------------------------------------------------------------------------------------

    def baseUrl(this, url: str) -> "PendingRequest":
        this.baseUrlText = url.rstrip("/")
        return this

    def withHeaders(this, headers: dict[str, Any]) -> "PendingRequest":
        this.headersMap.update({key: str(value) for key, value in headers.items()})
        return this

    def withHeader(this, name: str, value: Any) -> "PendingRequest":
        return this.withHeaders({name: value})

    def replaceHeaders(this, headers: dict[str, Any]) -> "PendingRequest":
        for key in list(this.headersMap):
            if key.lower() in {name.lower() for name in headers}:
                del this.headersMap[key]
        return this.withHeaders(headers)

    def withoutHeader(this, name: str) -> "PendingRequest":
        for key in list(this.headersMap):
            if key.lower() == name.lower():
                del this.headersMap[key]
        return this

    def accept(this, contentType: str) -> "PendingRequest":
        return this.withHeaders({"Accept": contentType})

    def acceptJson(this) -> "PendingRequest":
        return this.accept("application/json")

    def contentType(this, contentType: str) -> "PendingRequest":
        return this.withHeaders({"Content-Type": contentType})

    def asJson(this) -> "PendingRequest":
        this.bodyFormat = "json"
        return this.contentType("application/json")

    def asForm(this) -> "PendingRequest":
        this.bodyFormat = "form"
        return this.contentType("application/x-www-form-urlencoded")

    def asMultipart(this) -> "PendingRequest":
        this.bodyFormat = "multipart"
        return this

    def attach(this, name: str, contents: Any, filename: str | None = None, headers: dict[str, str] | None = None) -> "PendingRequest":
        """Send a file with the form. contents is what the file holds (text or bytes), an open file, or a
        Path to read. Text is never taken for a path, so a visitor's input cannot send a file of the server."""
        if isinstance(contents, (list, tuple)) and not isinstance(contents, bytes):
            for entry in contents:
                this.attach(*entry)
            return this
        if isinstance(contents, Path):
            data, filename = contents.read_bytes(), filename or contents.name
        elif hasattr(contents, "read"):
            data, opened = contents.read(), getattr(contents, "name", None)
            filename = filename or (os.path.basename(opened) if isinstance(opened, str) else None)
        else:
            data = contents
        this.pendingFiles.append({"name": name, "contents": data.encode() if isinstance(data, str) else data, "filename": filename, "headers": headers or {}})
        return this.asMultipart()

    def withBody(this, content: str | bytes, contentType: str = "application/json") -> "PendingRequest":
        this.bodyFormat = "body"
        this.pendingBody = content.encode() if isinstance(content, str) else content
        return this.contentType(contentType)

    def withQueryParameters(this, parameters: dict[str, Any]) -> "PendingRequest":
        this.queryParameters.update(parameters)
        return this

    def withUrlParameters(this, parameters: dict[str, Any]) -> "PendingRequest":
        this.urlParameters = {**getattr(this, "urlParameters", {}), **parameters}
        return this

    def withBasicAuth(this, username: str, password: str) -> "PendingRequest":
        token = base64.b64encode(f"{username}:{password}".encode()).decode()
        return this.withHeaders({"Authorization": f"Basic {token}"})

    def withDigestAuth(this, username: str, password: str) -> "PendingRequest":
        """Answer the server's challenge with a digest of the password, which is never sent itself."""
        this.digestAuth = (username, password)
        return this

    def withToken(this, token: str, tokenType: str = "Bearer") -> "PendingRequest":
        return this.withHeaders({"Authorization": f"{tokenType} {token}".strip()})

    def withoutToken(this) -> "PendingRequest":
        return this.withoutHeader("Authorization")

    def withUserAgent(this, userAgent: str | bool) -> "PendingRequest":
        this.userAgentText = None if userAgent is False else str(userAgent)
        return this.withHeaders({"User-Agent": this.userAgentText}) if this.userAgentText else this.withoutHeader("User-Agent")

    def withCookies(this, cookies: dict[str, str], domain: str | None = None) -> "PendingRequest":
        this.cookiesMap.update(cookies)
        return this

    def timeout(this, seconds: float) -> "PendingRequest":
        this.timeoutSeconds = seconds
        return this

    def connectTimeout(this, seconds: float) -> "PendingRequest":
        this.connectTimeoutSeconds = seconds
        return this

    def retry(this, times: int | Iterable[int], sleepMilliseconds: int | Callable = 0, when: Callable | None = None, throw: bool = True) -> "PendingRequest":
        if not isinstance(times, int):
            delays = list(times)
            this.retryTimes = len(delays) + 1
            this.retryDelay = lambda attempt, error, delays=delays: delays[min(attempt - 1, len(delays) - 1)]
        else:
            this.retryTimes = max(times, 1)
            this.retryDelay = sleepMilliseconds
        this.retryWhen = when
        this.retryThrow = throw
        return this

    def withoutVerifying(this) -> "PendingRequest":
        this.verifyTls = False
        return this

    def withOptions(this, options: dict[str, Any]) -> "PendingRequest":
        this.optionsMap.update(options)
        if "verify" in options:
            this.verifyTls = options["verify"]
        if "timeout" in options:
            this.timeoutSeconds = options["timeout"]
        if "allow_redirects" in options:
            this.followRedirects = bool(options["allow_redirects"])
        if "proxy" in options:
            this.proxyUrl = options["proxy"]
        return this

    def withoutRedirecting(this) -> "PendingRequest":
        this.followRedirects = False
        return this

    def maxRedirects(this, count: int) -> "PendingRequest":
        this.redirectLimit = count
        return this

    def sinkTo(this, path: str) -> "PendingRequest":
        this.sink = path
        return this

    def throw_(this, callback: Callable | None = None) -> "PendingRequest":
        """Raise on 4xx and 5xx before the response is returned. Named throw_ because the response has throw()."""
        this.throwOnFailure = True
        this.throwCallback = callback
        return this

    def throwIf(this, condition: Any) -> "PendingRequest":
        decided = condition() if callable(condition) else condition
        return this.throw_() if decided else this

    def throwUnless(this, condition: Any) -> "PendingRequest":
        decided = condition() if callable(condition) else condition
        return this if decided else this.throw_()

    def beforeSending(this, callback: Callable[[Request, dict[str, Any]], Any]) -> "PendingRequest":
        this.beforeSendingCallbacks.append(callback)
        return this

    def withMiddleware(this, middleware: Callable) -> "PendingRequest":
        this.middlewareList.append(middleware)
        return this

    def withRequestMiddleware(this, middleware: Callable[[Request], Request | None]) -> "PendingRequest":
        def wrap(request: Request, nextHandler: Callable[[Request], Response]) -> Response:
            return nextHandler(middleware(request) or request)

        async def wrapAsync(request: Request, nextHandler: Callable[[Request], Any]) -> Response:
            return await nextHandler(await _settled(middleware(request)) or request)

        wrap.asyncLayer = wrapAsync  # type: ignore[attr-defined]
        return this.withMiddleware(wrap)

    def withResponseMiddleware(this, middleware: Callable[[Response], Response | None]) -> "PendingRequest":
        def wrap(request: Request, nextHandler: Callable[[Request], Response]) -> Response:
            response = nextHandler(request)
            return middleware(response) or response

        async def wrapAsync(request: Request, nextHandler: Callable[[Request], Any]) -> Response:
            response = await nextHandler(request)
            return await _settled(middleware(response)) or response

        wrap.asyncLayer = wrapAsync  # type: ignore[attr-defined]
        return this.withMiddleware(wrap)

    def async_(this) -> "PendingRequest":
        this.asyncMode = True
        return this

    def stub(this, callback: Callable) -> "PendingRequest":
        this.stubCallbacks.append(callback)
        return this

    def preventStrayRequests(this, prevent: bool = True) -> "PendingRequest":
        this.preventStray = prevent
        return this

    def allowStrayRequests(this) -> "PendingRequest":
        return this.preventStrayRequests(False)

    def when(this, condition: Any, callback: Callable[["PendingRequest"], Any], default: Callable | None = None) -> "PendingRequest":
        if condition:
            callback(this)
        elif default is not None:
            default(this)
        return this

    def unless(this, condition: Any, callback: Callable[["PendingRequest"], Any], default: Callable | None = None) -> "PendingRequest":
        return this.when(not condition, callback, default)

    # Verbs --------------------------------------------------------------------------------------------

    def get(this, url: str, query: dict[str, Any] | str | None = None) -> Response:
        return this.send("GET", url, {"query": query} if query is not None else {})

    def head(this, url: str, query: dict[str, Any] | str | None = None) -> Response:
        return this.send("HEAD", url, {"query": query} if query is not None else {})

    def post(this, url: str, data: Any = None) -> Response:
        return this.send("POST", url, {this.bodyFormat: data} if data is not None else {})

    def patch(this, url: str, data: Any = None) -> Response:
        return this.send("PATCH", url, {this.bodyFormat: data} if data is not None else {})

    def put(this, url: str, data: Any = None) -> Response:
        return this.send("PUT", url, {this.bodyFormat: data} if data is not None else {})

    def delete(this, url: str, data: Any = None) -> Response:
        return this.send("DELETE", url, {this.bodyFormat: data} if data is not None else {})

    def options(this, url: str, data: Any = None) -> Response:
        return this.send("OPTIONS", url, {this.bodyFormat: data} if data is not None else {})

    def send(this, method: str, url: str, options: dict[str, Any] | None = None) -> Response:
        request = this._buildRequest(method, url, dict(options or {}))
        attempt = 0
        while True:
            attempt += 1
            try:
                response = this._dispatch(request)
            except ConnectionException as error:
                waitFor = this._retryAfterConnectionError(attempt, error)
            else:
                waitFor = this._retryAfterResponse(attempt, response)
                if waitFor is None:
                    return response
            if waitFor:
                time.sleep(waitFor)

    # Async verbs: the same request, retries, middleware, fakes and recording, sent on httpx.AsyncClient.

    async def _getAsync(this, url: str, query: dict[str, Any] | str | None = None) -> Response:
        return await this._sendAsync("GET", url, {"query": query} if query is not None else {})

    async def _headAsync(this, url: str, query: dict[str, Any] | str | None = None) -> Response:
        return await this._sendAsync("HEAD", url, {"query": query} if query is not None else {})

    async def _postAsync(this, url: str, data: Any = None) -> Response:
        return await this._sendAsync("POST", url, {this.bodyFormat: data} if data is not None else {})

    async def _patchAsync(this, url: str, data: Any = None) -> Response:
        return await this._sendAsync("PATCH", url, {this.bodyFormat: data} if data is not None else {})

    async def _putAsync(this, url: str, data: Any = None) -> Response:
        return await this._sendAsync("PUT", url, {this.bodyFormat: data} if data is not None else {})

    async def _deleteAsync(this, url: str, data: Any = None) -> Response:
        return await this._sendAsync("DELETE", url, {this.bodyFormat: data} if data is not None else {})

    async def _optionsAsync(this, url: str, data: Any = None) -> Response:
        return await this._sendAsync("OPTIONS", url, {this.bodyFormat: data} if data is not None else {})

    async def _sendAsync(this, method: str, url: str, options: dict[str, Any] | None = None) -> Response:
        import asyncio

        request = this._buildRequest(method, url, dict(options or {}))
        attempt = 0
        while True:
            attempt += 1
            try:
                response = await this._dispatchAsync(request)
            except ConnectionException as error:
                waitFor = this._retryAfterConnectionError(attempt, error)
            else:
                waitFor = this._retryAfterResponse(attempt, response)
                if waitFor is None:
                    return response
            if waitFor:
                await asyncio.sleep(waitFor)

    # Retrying: one set of rules for send and send. Each returns how many seconds to wait before
    # the next attempt, None when the response is final, or raises when the request has failed for good.

    def _retryAfterConnectionError(this, attempt: int, error: ConnectionException) -> float:
        if attempt < this.retryTimes and this._shouldRetry(error):
            return this._secondsBeforeRetry(attempt, error)
        raise error

    def _retryAfterResponse(this, attempt: int, response: Response) -> float | None:
        if response.failed() and this.retryTimes > 1:
            failure = RequestException(response)
            if attempt < this.retryTimes and this._shouldRetry(failure):
                return this._secondsBeforeRetry(attempt, failure)
            if this.retryThrow or this.throwOnFailure:
                if this.throwCallback is not None:
                    this.throwCallback(response, failure)
                raise failure
            return None
        if this.throwOnFailure and response.failed():
            response.throw(this.throwCallback)
        return None

    def _shouldRetry(this, error: BaseException) -> bool:
        if this.retryWhen is None:
            return True
        return bool(this.retryWhen(error, this))

    def _secondsBeforeRetry(this, attempt: int, error: BaseException) -> float:
        delay = this.retryDelay(attempt, error) if callable(this.retryDelay) else this.retryDelay
        if delay and not this.factory.sleepingDisabled:
            return delay / 1000
        return 0

    def _sleepBeforeRetry(this, attempt: int, error: BaseException) -> None:
        waitFor = this._secondsBeforeRetry(attempt, error)
        if waitFor:
            time.sleep(waitFor)

    def _buildRequest(this, method: str, url: str, options: dict[str, Any]) -> Request:
        fullUrl = this._expandUrl(url)
        query = dict(this.queryParameters)
        if "query" in options and options["query"] is not None:
            extra = options["query"]
            if isinstance(extra, str):
                query.update({key: values[0] if len(values) == 1 else values for key, values in urllib.parse.parse_qs(extra).items()})
            else:
                query.update(extra)
        if query:
            separator = "&" if "?" in fullUrl else "?"
            fullUrl = fullUrl + separator + urllib.parse.urlencode(query, doseq=True)
        headers = dict(this.headersMap)
        if this.cookiesMap:
            headers["Cookie"] = "; ".join(f"{key}={value}" for key, value in this.cookiesMap.items())
        headers.setdefault("User-Agent", this.userAgentText or "Venom/1.0")
        body = b""
        data: Any = None
        files = list(this.pendingFiles)
        if this.bodyFormat == "body" and this.pendingBody is not None:
            body = this.pendingBody
        elif "multipart" in options or files or this.bodyFormat == "multipart":
            data = options.get("multipart") or options.get("json") or options.get("form") or {}
            body, boundary = _encodeMultipart(data if isinstance(data, dict) else {}, files)
            headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
        elif "form" in options:
            data = options["form"]
            body = urllib.parse.urlencode(_flattenForm(data), doseq=True).encode()
            headers.setdefault("Content-Type", "application/x-www-form-urlencoded")
        elif "json" in options:
            data = options["json"]
            body = jsonModule.dumps(data, default=_jsonDefault).encode()
            headers["Content-Type"] = "application/json"
        if method.upper() in {"POST", "PUT", "PATCH", "DELETE"} and "Content-Type" not in headers and body == b"":
            headers.setdefault("Content-Type", "application/json" if this.bodyFormat == "json" else "application/x-www-form-urlencoded")
        return Request(method, fullUrl, headers, body, data, files)

    def _expandUrl(this, url: str) -> str:
        parameters = getattr(this, "urlParameters", {})
        for key, value in parameters.items():
            url = url.replace("{+" + key + "}", str(value))
            url = url.replace("{" + key + "}", urllib.parse.quote(str(value), safe=""))
        if re.match(r"^[a-z][a-z0-9+.-]*://", url, re.IGNORECASE):
            return url
        if this.baseUrlText:
            return this.baseUrlText + "/" + url.lstrip("/") if url else this.baseUrlText
        return url

    def _dispatch(this, request: Request) -> Response:
        def transport(finalRequest: Request) -> Response:
            for callback in this.beforeSendingCallbacks:
                callback(finalRequest, this.optionsMap)
            return this.factory.perform(this, finalRequest)

        handler = transport
        for middleware in reversed(this.middlewareList):
            handler = (lambda nextHandler, layer: (lambda incoming: layer(incoming, nextHandler)))(handler, middleware)
        return handler(request)

    async def _dispatchAsync(this, request: Request) -> Response:
        """The same middleware chain as _dispatch. An `async def` middleware awaits next(request); a sync
        one runs on a worker thread, and its next(request) hands the rest of the chain back to the loop."""
        import asyncio

        from venom.support.asynchronous import isAsync, runSync

        async def transport(finalRequest: Request) -> Response:
            for callback in this.beforeSendingCallbacks:
                result = callback(finalRequest, this.optionsMap)
                if inspect.isawaitable(result):
                    await result
            return await this.factory._performAsync(this, finalRequest)

        def layered(nextHandler: Callable[[Request], Any], layer: Callable) -> Callable[[Request], Any]:
            asyncForm = getattr(layer, "asyncLayer", None)
            if asyncForm is not None:
                return lambda incoming: asyncForm(incoming, nextHandler)
            if isAsync(layer):
                return lambda incoming: layer(incoming, nextHandler)

            async def onAThread(incoming: Request) -> Response:
                loop = asyncio.get_running_loop()

                def nextFromThread(passed: Request) -> Response:
                    return asyncio.run_coroutine_threadsafe(nextHandler(passed), loop).result()

                return await runSync(layer, incoming, nextFromThread)

            return onAThread

        handler: Callable[[Request], Any] = transport
        for middleware in reversed(this.middlewareList):
            handler = layered(handler, middleware)
        return await handler(request)

    def pool(this, callback: Callable[["Pool"], Any]) -> dict[Any, Response]:
        return this.factory.pool(callback)

    async def _poolAsync(this, callback: Callable[["Pool"], Any]) -> dict[Any, Response]:
        return await this.factory._poolAsync(callback)

    def __getattr__(this, name: str) -> Any:
        macro = this.factory.macros.get(name)
        if macro is not None:
            return lambda *args, **kwargs: macro(this, *args, **kwargs) or this
        raise AttributeError(f"PendingRequest has no attribute {name}")


class Pool:
    def __init__(this, factory: "Factory") -> None:
        this.factory = factory
        this.entries: list[tuple[Any, PendingRequest]] = []
        this.pendingKey: Any = None

    def as_(this, key: Any) -> PendingRequest:
        this.pendingKey = key
        return this._pending()

    def _pending(this) -> PendingRequest:
        pending = this.factory.newPendingRequest()
        key = this.pendingKey if this.pendingKey is not None else len(this.entries)
        this.pendingKey = None
        recording = _RecordingRequest(pending)
        this.entries.append((key, recording))
        return recording  # type: ignore[return-value]

    def __getattr__(this, name: str) -> Any:
        return getattr(this._pending(), name)


class _RecordingRequest:
    """Stands in for a PendingRequest inside Http.pool: records the verb call, the pool sends it later."""

    def __init__(this, pending: PendingRequest) -> None:
        this.pending = pending
        this.call: tuple[str, tuple, dict] | None = None

    def __getattr__(this, name: str) -> Any:
        target = getattr(this.pending, name)
        verb = name
        if verb in {"get", "head", "post", "patch", "put", "delete", "options", "send"}:
            def record(*args: Any, **kwargs: Any) -> "_RecordingRequest":
                this.call = (verb, args, kwargs)
                return this

            return record
        if callable(target):
            def chain(*args: Any, **kwargs: Any) -> Any:
                result = target(*args, **kwargs)
                return this if result is this.pending else result

            return chain
        return target

    def run(this) -> Response:
        if this.call is None:
            raise HttpClientException("A pooled request was configured but never sent.")
        name, args, kwargs = this.call
        return getattr(this.pending, name)(*args, **kwargs)

    async def runAsync(this) -> Response:
        if this.call is None:
            raise HttpClientException("A pooled request was configured but never sent.")
        name, args, kwargs = this.call
        return await getattr(this.pending, "_" + name + "Async")(*args, **kwargs)


class ResponseSequence:
    def __init__(this, responses: list[Any] | None = None) -> None:
        this.responses = list(responses or [])
        this.failWhenEmpty = True
        this.emptyResponse: Any = None

    def push(this, body: Any = "", status: int = 200, headers: dict[str, str] | None = None) -> "ResponseSequence":
        this.responses.append(Factory.response(body, status, headers))
        return this

    def pushStatus(this, status: int, headers: dict[str, str] | None = None) -> "ResponseSequence":
        return this.push("", status, headers)

    def pushFile(this, path: str, status: int = 200, headers: dict[str, str] | None = None) -> "ResponseSequence":
        from pathlib import Path

        return this.push(Path(path).read_bytes(), status, headers)

    def pushResponse(this, response: Any) -> "ResponseSequence":
        this.responses.append(response)
        return this

    def whenEmpty(this, response: Any) -> "ResponseSequence":
        this.failWhenEmpty = False
        this.emptyResponse = response
        return this

    def dontFailWhenEmpty(this) -> "ResponseSequence":
        return this.whenEmpty(Factory.response())

    def isEmpty(this) -> bool:
        return not this.responses

    def __call__(this, request: Request) -> Any:
        if not this.responses:
            if this.failWhenEmpty:
                raise HttpClientException("Attempted to fetch a response from an empty fake response sequence.")
            return this.emptyResponse(request) if callable(this.emptyResponse) else this.emptyResponse
        return this.responses.pop(0)


@awaitable
class Factory:
    """What the Http facade talks to: builds PendingRequests, performs them, fakes and records them."""

    def __init__(this) -> None:
        this.recording = False
        this.recorded: list[tuple[Request, Response | None]] = []
        this.stubs: list[Callable[[Request], Any]] = []
        this.strayPrevented = False
        this.sleepingDisabled = False
        this.macros: dict[str, Callable] = {}
        this.globalOptions: list[Callable[[PendingRequest], Any]] = []
        this.responseSequences: list[ResponseSequence] = []
        this.transport: Callable[[PendingRequest, Request], Response] | None = None
        this.asyncTransport: Callable[[PendingRequest, Request], Any] | None = None

    # Building ---------------------------------------------------------------------------------------

    def newPendingRequest(this) -> PendingRequest:
        pending = PendingRequest(this)
        pending.preventStray = this.strayPrevented
        for configure in this.globalOptions:
            configure(pending)
        return pending

    def macro(this, name: str, callback: Callable) -> None:
        this.macros[name] = callback

    def globalRequestMiddleware(this, middleware: Callable) -> None:
        this.globalOptions.append(lambda pending: pending.withRequestMiddleware(middleware))

    def globalResponseMiddleware(this, middleware: Callable) -> None:
        this.globalOptions.append(lambda pending: pending.withResponseMiddleware(middleware))

    def globalMiddleware(this, middleware: Callable) -> None:
        this.globalOptions.append(lambda pending: pending.withMiddleware(middleware))

    def globalOptions_(this, options: dict[str, Any] | Callable) -> None:
        this.globalOptions.append(options if callable(options) else (lambda pending: pending.withOptions(options)))

    # Performing -------------------------------------------------------------------------------------

    def perform(this, pending: PendingRequest, request: Request) -> Response:
        response: Response | None = None
        try:
            response = this._fakedResponse(pending, request)
            if response is None:
                response = (this.transport or _sendOverTheWire)(pending, request)
            return response
        finally:
            if this.recording:
                this.recorded.append((request, response))

    async def _performAsync(this, pending: PendingRequest, request: Request) -> Response:
        """perform() for async code: the same fakes and recording, then httpx.AsyncClient for the wire.
        A sync transport set on the factory still works: it runs on a worker thread."""
        from venom.support.asynchronous import runSync

        response: Response | None = None
        try:
            response = this._fakedResponse(pending, request)
            if response is None:
                if this.asyncTransport is not None:
                    response = await this.asyncTransport(pending, request)
                elif this.transport is not None:
                    response = await runSync(this.transport, pending, request)
                else:
                    response = await _sendOverTheWireAsync(pending, request)
            return response
        finally:
            if this.recording:
                this.recorded.append((request, response))

    def _fakedResponse(this, pending: PendingRequest, request: Request) -> Response | None:
        """The response a fake gives for this request, None to send it for real, or a stray-request error."""
        for stub in [*pending.stubCallbacks, *this.stubs]:
            result = stub(request)
            if result is None:
                continue
            return _materialise(result, request)
        if pending.preventStray or this.strayPrevented:
            raise StrayRequestException(f"Attempted request to [{request.url()}] without a matching fake.")
        return None

    def pool(this, callback: Callable[[Pool], Any]) -> dict[Any, Response]:
        import concurrent.futures

        pool = Pool(this)
        callback(pool)
        results: dict[Any, Any] = {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(len(pool.entries), 1)) as executor:
            futures = {key: executor.submit(recording.run) for key, recording in pool.entries}
            for key, future in futures.items():
                try:
                    results[key] = future.result()
                except Exception as error:  # noqa: BLE001
                    results[key] = error
        return results

    async def _poolAsync(this, callback: Callable[[Pool], Any]) -> dict[Any, Response]:
        """Http.pool for async code: every request is sent at the same time on the event loop."""
        import asyncio

        pool = Pool(this)
        callback(pool)
        keys = [key for key, _ in pool.entries]
        outcomes = await asyncio.gather(*(recording.runAsync() for _, recording in pool.entries), return_exceptions=True)
        return dict(zip(keys, outcomes))

    # Faking -----------------------------------------------------------------------------------------

    @staticmethod
    def response(body: Any = "", status: int = 200, headers: dict[str, str] | None = None) -> Callable[[Request], Response]:
        headers = dict(headers or {})
        if isinstance(body, (dict, list)):
            payload = jsonModule.dumps(body, default=_jsonDefault).encode()
            headers.setdefault("Content-Type", "application/json")
        elif isinstance(body, bytes):
            payload = body
        else:
            payload = str(body if body is not None else "").encode()
        return lambda request: Response(status, payload, headers, request)

    @staticmethod
    def failedConnection(message: str | None = None) -> Callable[[Request], Any]:
        def raiseIt(request: Request) -> NoReturn:
            raise ConnectionException(message or f"Connection to [{request.url()}] failed.")

        return raiseIt

    @staticmethod
    def sequence(responses: list[Any] | None = None) -> ResponseSequence:
        return ResponseSequence(responses)

    def fakeSequence(this, urlPattern: str = "*") -> ResponseSequence:
        sequence = ResponseSequence()
        this.fake({urlPattern: sequence})
        return sequence

    def fake(this, callback: Any = None) -> "Factory":
        this.recording = True
        if callback is None:
            this.stubs.append(lambda request: Factory.response()(request))
        elif isinstance(callback, dict):
            for pattern, handler in callback.items():
                this.stubs.append(this._stubUrl(pattern, handler))
        elif callable(callback):
            this.stubs.append(callback)
        else:
            raise TypeError("Http.fake expects a dict of url patterns, a callable, or nothing.")
        return this

    def _stubUrl(this, pattern: str, handler: Any) -> Callable[[Request], Any]:
        def stub(request: Request) -> Any:
            if not _urlMatches(pattern, request.url()):
                return None
            if isinstance(handler, ResponseSequence):
                return handler(request)
            if callable(handler):
                return handler(request)
            return handler

        return stub

    def preventStrayRequests(this, prevent: bool = True) -> "Factory":
        this.strayPrevented = prevent
        return this

    def allowStrayRequests(this) -> "Factory":
        return this.preventStrayRequests(False)

    def record(this) -> "Factory":
        this.recording = True
        return this

    def stubUrl(this, pattern: str, handler: Any) -> "Factory":
        return this.fake({pattern: handler})

    def restore(this) -> "Factory":
        this.recording = False
        this.recorded = []
        this.stubs = []
        this.strayPrevented = False
        return this

    def disableSleep(this) -> None:
        this.sleepingDisabled = True

    # Inspecting -------------------------------------------------------------------------------------

    def recordedPairs(this, callback: Callable | None = None) -> list[tuple[Request, Response | None]]:
        if callback is None:
            return list(this.recorded)
        return [pair for pair in this.recorded if _acceptsPair(callback, pair)]

    def recorded_(this, callback: Callable | None = None) -> list[tuple[Request, Response | None]]:
        return this.recordedPairs(callback)

    def assertSent(this, callback: Callable) -> None:
        assert this.recordedPairs(callback), "An expected request was not recorded."

    def assertSentCount(this, count: int) -> None:
        assert len(this.recorded) == count, f"Expected {count} requests, {len(this.recorded)} were recorded."

    def assertSentInOrder(this, callbacks: list[Any]) -> None:
        this.assertSentCount(len(callbacks))
        for index, callback in enumerate(callbacks):
            request, response = this.recorded[index]
            matcher = (lambda req, res, url=callback: req.url() == url) if isinstance(callback, str) else callback
            assert _acceptsPair(matcher, (request, response)), f"Request {index} was not the one expected."

    def assertNotSent(this, callback: Callable) -> None:
        assert not this.recordedPairs(callback), "An unexpected request was recorded."

    def assertNothingSent(this) -> None:
        assert not this.recorded, f"{len(this.recorded)} unexpected requests were recorded."

    def assertSequencesAreEmpty(this) -> None:
        for sequence in this.responseSequences:
            assert sequence.isEmpty(), "A fake response sequence still has responses."


def _acceptsPair(callback: Callable, pair: tuple[Request, Response | None]) -> bool:
    import inspect

    request, response = pair
    try:
        count = len([parameter for parameter in inspect.signature(callback).parameters.values()
                     if parameter.kind in (parameter.POSITIONAL_ONLY, parameter.POSITIONAL_OR_KEYWORD)])
    except (TypeError, ValueError):
        count = 1
    return bool(callback(request, response) if count >= 2 else callback(request))


async def _settled(value: Any) -> Any:
    """Await value when a middleware handed back an awaitable, otherwise return it as it is."""
    return await value if inspect.isawaitable(value) else value


def _materialise(result: Any, request: Request) -> Response:
    if isinstance(result, Response):
        return result
    if callable(result):
        return _materialise(result(request), request)
    if isinstance(result, ResponseSequence):
        return _materialise(result(request), request)
    return Factory.response(result)(request)


def _urlMatches(pattern: str, url: str) -> bool:
    if pattern in {"*", "**"}:
        return True
    candidates = [url]
    stripped = re.sub(r"^[a-z][a-z0-9+.-]*://", "", url, flags=re.IGNORECASE)
    candidates.append(stripped)
    candidates.append(stripped.split("?", 1)[0])
    candidates.append(url.split("?", 1)[0])
    patterns = [pattern]
    if "://" not in pattern:
        patterns.append("*://" + pattern)
    if not pattern.endswith("*"):
        patterns.extend(candidate + "/*" for candidate in list(patterns))
    for candidate in candidates:
        for option in patterns:
            if fnmatch.fnmatchcase(candidate, option) or fnmatch.fnmatchcase(candidate.rstrip("/"), option.rstrip("/")):
                return True
    return False


def _flattenForm(data: Any, prefix: str = "") -> dict[str, Any]:
    if not isinstance(data, dict):
        return {prefix: data} if prefix else {}
    flat: dict[str, Any] = {}
    for key, value in data.items():
        name = f"{prefix}[{key}]" if prefix else str(key)
        if isinstance(value, dict):
            flat.update(_flattenForm(value, name))
        elif isinstance(value, (list, tuple)):
            for index, item in enumerate(value):
                flat.update(_flattenForm(item, f"{name}[{index}]") if isinstance(item, dict) else {f"{name}[]": item})
        else:
            flat[name] = "" if value is None else value
    return flat


def _encodeMultipart(fields: dict[str, Any], files: list[dict]) -> tuple[bytes, str]:
    boundary = "----VenomFormBoundary" + uuid.uuid4().hex
    chunks: list[bytes] = []
    for key, value in _flattenForm(fields).items():
        chunks.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{key}\"\r\n\r\n{value}\r\n".encode())
    for file in files:
        filename = file.get("filename") or file["name"]
        contentType = (file.get("headers") or {}).get("Content-Type") or mimetypes.guess_type(filename)[0] or "application/octet-stream"
        chunks.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{file['name']}\"; filename=\"{filename}\"\r\nContent-Type: {contentType}\r\n\r\n".encode())
        chunks.append(file["contents"] + b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode())
    return b"".join(chunks), boundary


def _jsonDefault(value: Any) -> Any:
    import datetime as dt

    if hasattr(value, "toArray"):
        return value.toArray()
    if isinstance(value, (dt.datetime, dt.date)):
        return value.isoformat()
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _sendOverTheWire(pending: PendingRequest, request: Request) -> Response:
    try:
        import httpx  # type: ignore[import-not-found]
    except ImportError:
        httpx = None
    if httpx is not None:
        return _sendWithHttpx(httpx, pending, request)
    return _sendWithUrllib(pending, request)


def _sendWithHttpx(httpx: Any, pending: PendingRequest, request: Request) -> Response:
    try:
        with httpx.Client(**_httpxClientOptions(httpx, pending)) as client:
            raw = client.request(request.method(), request.url(), headers=request.headers(), content=request.bodyBytes)
    except httpx.TimeoutException as error:
        raise ConnectionException(f"Request to [{request.url()}] timed out.") from error
    except httpx.TransportError as error:
        raise ConnectionException(f"Connection to [{request.url()}] failed: {error}") from error
    if pending.sink:
        from pathlib import Path

        Path(pending.sink).write_bytes(raw.content)
    return _responseFromHttpx(raw, request)


async def _sendOverTheWireAsync(pending: PendingRequest, request: Request) -> Response:
    """The async wire: httpx.AsyncClient (httpx is a framework dependency, so nothing extra to install)."""
    from venom.support.asynchronous import requirePackage, runSync

    httpx = requirePackage("httpx", "The async HTTP client")
    try:
        async with httpx.AsyncClient(**_httpxClientOptions(httpx, pending)) as client:
            raw = await client.request(request.method(), request.url(), headers=request.headers(), content=request.bodyBytes)
    except httpx.TimeoutException as error:
        raise ConnectionException(f"Request to [{request.url()}] timed out.") from error
    except httpx.TransportError as error:
        raise ConnectionException(f"Connection to [{request.url()}] failed: {error}") from error
    if pending.sink:
        from pathlib import Path

        await runSync(Path(pending.sink).write_bytes, raw.content)
    return _responseFromHttpx(raw, request)


def _httpxClientOptions(httpx: Any, pending: PendingRequest) -> dict[str, Any]:
    options: dict[str, Any] = {
        "verify": pending.verifyTls,
        "timeout": httpx.Timeout(pending.timeoutSeconds, connect=pending.connectTimeoutSeconds or pending.timeoutSeconds),
        "follow_redirects": pending.followRedirects,
        "max_redirects": pending.redirectLimit,
        "proxy": pending.proxyUrl,
    }
    if pending.digestAuth:
        options["auth"] = httpx.DigestAuth(*pending.digestAuth)
    if "transport" in pending.optionsMap:          # an httpx transport, e.g. httpx.MockTransport in tests
        options["transport"] = pending.optionsMap["transport"]
    return options


def _responseFromHttpx(raw: Any, request: Request) -> Response:
    headers: dict[str, str] = {}
    for key, value in raw.headers.multi_items():
        headers[key] = f"{headers[key]}\n{value}" if key in headers else value
    return Response(raw.status_code, raw.content, headers, request)


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(this, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        return None


def _sendWithUrllib(pending: PendingRequest, request: Request) -> Response:
    handlers: list[Any] = []
    if pending.verifyTls is False:
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        handlers.append(urllib.request.HTTPSHandler(context=context))
    elif isinstance(pending.verifyTls, str):
        handlers.append(urllib.request.HTTPSHandler(context=ssl.create_default_context(cafile=pending.verifyTls)))
    if not pending.followRedirects:
        handlers.append(_NoRedirects())
    if pending.proxyUrl:
        handlers.append(urllib.request.ProxyHandler({"http": pending.proxyUrl, "https": pending.proxyUrl}))
    opener = urllib.request.build_opener(*handlers)
    outgoing = urllib.request.Request(request.url(), data=request.bodyBytes or None, method=request.method(), headers=request.headers())
    try:
        with opener.open(outgoing, timeout=pending.timeoutSeconds) as raw:
            body = raw.read()
            headers = _headersFrom(raw.headers)
            status = raw.status
    except urllib.error.HTTPError as error:
        body = error.read()
        headers = _headersFrom(error.headers)
        status = error.code
    except urllib.error.URLError as error:
        if isinstance(error.reason, TimeoutError) or "timed out" in str(error.reason):
            raise ConnectionException(f"Request to [{request.url()}] timed out.") from error
        raise ConnectionException(f"Connection to [{request.url()}] failed: {error.reason}") from error
    except TimeoutError as error:
        raise ConnectionException(f"Request to [{request.url()}] timed out.") from error
    if pending.sink:
        from pathlib import Path

        Path(pending.sink).write_bytes(body)
    return Response(status, body, headers, request)


def _headersFrom(message: Any) -> dict[str, str]:
    headers: dict[str, str] = {}
    for key, value in message.items():
        headers[key] = f"{headers[key]}\n{value}" if key in headers else value
    return headers


@awaitable
class HttpFacade:
    """Http.get(...) and friends. Every PendingRequest option is reachable here too: Http.withToken(...).get(...)."""

    factory = Factory()

    @classmethod
    def newFactory(cls) -> Factory:
        cls.factory = Factory()
        return cls.factory

    @classmethod
    def fake(cls, callback: Any = None) -> Factory:
        return cls.factory.fake(callback)

    @classmethod
    def fakeSequence(cls, urlPattern: str = "*") -> ResponseSequence:
        return cls.factory.fakeSequence(urlPattern)

    @classmethod
    def response(cls, body: Any = "", status: int = 200, headers: dict[str, str] | None = None) -> Callable[[Request], Response]:
        return Factory.response(body, status, headers)

    @classmethod
    def failedConnection(cls, message: str | None = None) -> Callable[[Request], Any]:
        return Factory.failedConnection(message)

    @classmethod
    def sequence(cls, responses: list[Any] | None = None) -> ResponseSequence:
        return Factory.sequence(responses)

    @classmethod
    def preventStrayRequests(cls, prevent: bool = True) -> Factory:
        return cls.factory.preventStrayRequests(prevent)

    @classmethod
    def allowStrayRequests(cls) -> Factory:
        return cls.factory.allowStrayRequests()

    @classmethod
    def record(cls) -> Factory:
        return cls.factory.record()

    @classmethod
    def restore(cls) -> Factory:
        return cls.factory.restore()

    @classmethod
    def recorded(cls, callback: Callable | None = None) -> list[tuple[Request, Response | None]]:
        return cls.factory.recordedPairs(callback)

    @classmethod
    def assertSent(cls, callback: Callable) -> None:
        cls.factory.assertSent(callback)

    @classmethod
    def assertSentCount(cls, count: int) -> None:
        cls.factory.assertSentCount(count)

    @classmethod
    def assertSentInOrder(cls, callbacks: list[Any]) -> None:
        cls.factory.assertSentInOrder(callbacks)

    @classmethod
    def assertNotSent(cls, callback: Callable) -> None:
        cls.factory.assertNotSent(callback)

    @classmethod
    def assertNothingSent(cls) -> None:
        cls.factory.assertNothingSent()

    @classmethod
    def macro(cls, name: str, callback: Callable) -> None:
        cls.factory.macro(name, callback)

    @classmethod
    def globalRequestMiddleware(cls, middleware: Callable) -> None:
        cls.factory.globalRequestMiddleware(middleware)

    @classmethod
    def globalResponseMiddleware(cls, middleware: Callable) -> None:
        cls.factory.globalResponseMiddleware(middleware)

    @classmethod
    def globalMiddleware(cls, middleware: Callable) -> None:
        cls.factory.globalMiddleware(middleware)

    @classmethod
    def globalOptions(cls, options: dict[str, Any] | Callable) -> None:
        cls.factory.globalOptions_(options)

    @classmethod
    def pool(cls, callback: Callable[[Pool], Any]) -> dict[Any, Response]:
        return cls.factory.pool(callback)

    @classmethod
    async def _poolAsync(cls, callback: Callable[[Pool], Any]) -> dict[Any, Response]:
        return await cls.factory._poolAsync(callback)

    @classmethod
    def disableSleep(cls) -> None:
        cls.factory.disableSleep()

    @classmethod
    def createPendingRequest(cls) -> PendingRequest:
        return cls.factory.newPendingRequest()

    def __class_getitem__(cls, item: Any) -> Any:
        return cls


def _forward(name: str) -> classmethod:
    def method(cls: type[HttpFacade], *args: Any, **kwargs: Any) -> Any:
        return getattr(cls.factory.newPendingRequest(), name)(*args, **kwargs)

    method.__name__ = name
    return classmethod(method)


for _name in ("baseUrl", "withHeaders", "withHeader", "replaceHeaders", "withoutHeader", "accept", "acceptJson", "contentType", "asJson", "asForm",
              "asMultipart", "attach", "withBody", "withQueryParameters", "withUrlParameters", "withBasicAuth", "withDigestAuth", "withToken",
              "withoutToken", "withUserAgent", "withCookies", "timeout", "connectTimeout", "retry", "withoutVerifying", "withOptions",
              "withoutRedirecting", "maxRedirects", "sinkTo", "throw_", "throwIf", "throwUnless", "beforeSending", "withMiddleware",
              "withRequestMiddleware", "withResponseMiddleware", "async_", "stub", "when", "unless",
              "get", "head", "post", "patch", "put", "delete", "options", "send",
              "_getAsync", "_headAsync", "_postAsync", "_patchAsync", "_putAsync", "_deleteAsync", "_optionsAsync", "_sendAsync"):
    setattr(HttpFacade, _name, _forward(_name))

Http = HttpFacade

__all__ = ["ConnectionException", "Factory", "Http", "HttpClientException", "HttpFacade", "PendingRequest", "Pool", "Request",
           "RequestException", "Response", "ResponseSequence", "StrayRequestException"]
