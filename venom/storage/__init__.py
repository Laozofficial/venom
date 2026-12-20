"""Filesystem disks, Laravel's Storage facade, inside the framework:

    Storage.put('avatars/1.png', contents)
    Storage.disk('s3').put('reports/q4.pdf', contents, 'public')
    Storage.disk('public').url('avatars/1.png')         # http://app.test/storage/avatars/1.png
    request.file('avatar').store('avatars', 'public')  # a hashed name under storage/app/public/avatars
    Storage.fake('avatars'); Storage.disk('avatars').assertExists('1.png')

Drivers: local (the only one Laravel ships too), s3 (SigV4 by hand, no SDK, also works against
MinIO, R2, Spaces and any S3 compatible endpoint), ftp, sftp (paramiko), scoped (another disk under
a prefix), plus Storage.extend for one of your own. 'read-only': True makes any disk refuse writes.
config/filesystems.py holds the disks; `venom storage:link` makes public/storage point at
storage/app/public, and a local disk with `serve` set is also served by the app at its `url`.

Async code uses the same methods with Async: `await Storage.disk('s3').putAsync(path, contents)`,
`await Storage.getAsync(path)`. A local disk reads and writes through aiofiles (`venom install:async`);
every other disk runs the sync method on a worker thread, so the event loop is never held up.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import io
import json
import mimetypes
import os
import shutil
import urllib.parse
import uuid as uuidLibrary
import xml.etree.ElementTree as ElementTree
from pathlib import Path
from typing import Any, Callable, Iterable

from venom.support.asynchronous import requirePackage, runSync


class FileNotFoundException(FileNotFoundError):
    pass


class UnableToWriteFile(OSError):
    pass


def _toBytes(contents: Any) -> bytes:
    """What put() accepts: bytes, str, an UploadedFile, a file object, a Path, or a callable giving one of those."""
    if callable(contents) and not hasattr(contents, "read") and not hasattr(contents, "content"):
        contents = contents()
    if isinstance(contents, (bytes, bytearray)):
        return bytes(contents)
    if isinstance(contents, str):
        return contents.encode("utf-8")
    if hasattr(contents, "content") and callable(contents.content):
        return bytes(contents.content())
    if hasattr(contents, "read"):
        data = contents.read()
        return data.encode("utf-8") if isinstance(data, str) else bytes(data)
    if isinstance(contents, Path):
        return contents.read_bytes()
    raise TypeError(f"Cannot store a {type(contents).__name__} on a disk.")


def _options(options: Any) -> dict[str, Any]:
    """put(path, contents, 'public') and put(path, contents, {'visibility': 'public'}) both work."""
    if options is None:
        return {}
    if isinstance(options, str):
        return {"visibility": options}
    return dict(options)


def _hashName(file: Any, path: str = "") -> str:
    if hasattr(file, "hashName"):
        return file.hashName(path)
    name = Path(getattr(file, "name", "") or getattr(file, "filename", "") or "").suffix
    return f"{uuidLibrary.uuid4().hex}{name}"


def _isUpload(contents: Any) -> bool:
    """An UploadedFile: put() stores it under a hashed name, as Laravel's does."""
    return hasattr(contents, "content") and callable(contents.content) and hasattr(contents, "hashName")


def _fileTarget(path: str, file: Any, name: Any, options: Any) -> tuple[str, bytes, dict[str, Any]]:
    """Where putFileAs() writes, the bytes it writes, and its options."""
    if name is None or not isinstance(name, str):
        options, name = name, _hashName(file)
    target = _normalize(f"{path}/{name}") if path else _normalize(name)
    data = _toBytes(file if not isinstance(file, (str, os.PathLike)) else Path(file))
    return target, data, _options(options)


def _prepended(existing: bytes | None, new: bytes, separator: str) -> bytes:
    return new + (separator.encode() + existing if existing is not None else b"")


def _appended(existing: bytes | None, new: bytes, separator: str) -> bytes:
    return (existing + separator.encode() if existing is not None else b"") + new


def _normalize(path: str | os.PathLike) -> str:
    cleaned = str(path).replace("\\", "/").strip("/")
    parts = [part for part in cleaned.split("/") if part not in ("", ".")]
    if any(part == ".." for part in parts):
        raise ValueError(f"Path [{path}] climbs out of the disk root.")
    return "/".join(parts)


class Disk:
    """What every driver offers. Laravel calls this the Filesystem contract."""

    name: str = ""
    config: dict[str, Any]

    def __init__(this, config: dict[str, Any] | None = None) -> None:
        this.config = dict(config or {})
        this.throws = bool(this.config.get("throw", False))

    # Reading --------------------------------------------------------------------------------------

    def exists(this, path: str) -> bool:
        raise NotImplementedError

    def missing(this, path: str) -> bool:
        return not this.exists(path)

    def fileExists(this, path: str) -> bool:
        return this.exists(path)

    def fileMissing(this, path: str) -> bool:
        return not this.fileExists(path)

    def directoryExists(this, path: str) -> bool:
        raise NotImplementedError

    def directoryMissing(this, path: str) -> bool:
        return not this.directoryExists(path)

    def get(this, path: str) -> bytes | None:
        raise NotImplementedError

    def getString(this, path: str, encoding: str = "utf-8") -> str | None:
        data = this.get(path)
        return None if data is None else data.decode(encoding)

    def json(this, path: str) -> Any:
        data = this.get(path)
        return None if data is None else json.loads(data.decode("utf-8"))

    def readStream(this, path: str) -> io.BytesIO | None:
        data = this.get(path)
        return None if data is None else io.BytesIO(data)

    def size(this, path: str) -> int:
        raise NotImplementedError

    def lastModified(this, path: str) -> int:
        raise NotImplementedError

    def mimeType(this, path: str) -> str | None:
        return mimetypes.guess_type(path)[0]

    def checksum(this, path: str, algorithm: str = "md5") -> str | None:
        data = this.get(path)
        return None if data is None else hashlib.new(algorithm, data).hexdigest()

    # Writing --------------------------------------------------------------------------------------

    def put(this, path: str, contents: Any, options: Any = None) -> bool | str:
        """put(path, contents). Given a directory and an UploadedFile it stores the file under a
        hashed name and returns that path, as Laravel's does."""
        if _isUpload(contents):
            return this.putFile(path, contents, options)
        return this.write(path, _toBytes(contents), _options(options))

    def write(this, path: str, data: bytes, options: dict[str, Any]) -> bool:
        raise NotImplementedError

    def writeStream(this, path: str, stream: Any, options: Any = None) -> bool:
        return this.write(path, _toBytes(stream), _options(options))

    def putFile(this, path: str, file: Any = None, options: Any = None) -> str | bool:
        if file is None:
            path, file = "", path
        return this.putFileAs(path, file, _hashName(file), options)

    def putFileAs(this, path: str, file: Any, name: str | None = None, options: Any = None) -> str | bool:
        target, data, settings = _fileTarget(path, file, name, options)
        return target if this.write(target, data, settings) else False

    def prepend(this, path: str, data: str | bytes, separator: str = "\n") -> bool:
        existing = this.get(path) if this.exists(path) else None
        return this.write(path, _prepended(existing, _toBytes(data), separator), {})

    def append(this, path: str, data: str | bytes, separator: str = "\n") -> bool:
        existing = this.get(path) if this.exists(path) else None
        return this.write(path, _appended(existing, _toBytes(data), separator), {})

    def delete(this, paths: str | Iterable[str]) -> bool:
        names = [paths] if isinstance(paths, str) else list(paths)
        result = True
        for name in names:
            if not this.deleteOne(name):
                result = False
        return result

    def deleteOne(this, path: str) -> bool:
        raise NotImplementedError

    def copy(this, source: str, target: str) -> bool:
        data = this.get(source)
        if data is None:
            return False
        return this.write(target, data, {"visibility": this.getVisibility(source)})

    def move(this, source: str, target: str) -> bool:
        return this.copy(source, target) and this.deleteOne(source)

    # Visibility -----------------------------------------------------------------------------------

    def getVisibility(this, path: str) -> str:
        return str(this.config.get("visibility") or "private")

    def setVisibility(this, path: str, visibility: str) -> bool:
        return True

    # Directories ----------------------------------------------------------------------------------

    def files(this, directory: str = "", recursive: bool = False) -> list[str]:
        raise NotImplementedError

    def allFiles(this, directory: str = "") -> list[str]:
        return this.files(directory, recursive=True)

    def directories(this, directory: str = "", recursive: bool = False) -> list[str]:
        raise NotImplementedError

    def allDirectories(this, directory: str = "") -> list[str]:
        return this.directories(directory, recursive=True)

    def makeDirectory(this, path: str) -> bool:
        raise NotImplementedError

    def deleteDirectory(this, directory: str) -> bool:
        raise NotImplementedError

    # URLs and responses ---------------------------------------------------------------------------

    def url(this, path: str) -> str:
        base = str(this.config.get("url") or "").rstrip("/")
        if not base:
            raise RuntimeError(f"This disk [{this.name}] has no url configured.")
        return f"{base}/{_normalize(path)}"

    def temporaryUrl(this, path: str, expiration: Any, options: dict[str, Any] | None = None) -> str:
        raise RuntimeError(f"This disk [{this.name}] does not support temporary URLs.")

    def providesTemporaryUrls(this) -> bool:
        return False

    def path(this, path: str = "") -> str:
        raise RuntimeError(f"This disk [{this.name}] has no local path.")

    def response(this, path: str, name: str | None = None, headers: dict[str, str] | None = None, disposition: str = "inline") -> Any:
        from starlette.responses import Response

        data = this.get(path)
        if data is None:
            from venom.http.exceptions import HttpException

            raise HttpException(404, f"File [{path}] not found.")
        filename = name or Path(path).name
        sent = {"Content-Disposition": f'{disposition}; filename="{filename}"', **(headers or {})}
        return Response(data, media_type=this.mimeType(path) or "application/octet-stream", headers=sent)

    def download(this, path: str, name: str | None = None, headers: dict[str, str] | None = None) -> Any:
        return this.response(path, name, headers, "attachment")

    # Testing: on any disk, so Storage.fake() needs nothing special --------------------------------

    def assertExists(this, paths: str | Iterable[str], content: str | bytes | None = None) -> "Disk":
        for path in ([paths] if isinstance(paths, str) else paths):
            assert this.exists(path), f"Unable to find a file or directory at path [{path}]."
            if content is not None:
                actual = this.get(path)
                expected = content.encode("utf-8") if isinstance(content, str) else content
                assert actual == expected, f"File [{path}] was found, but content [{actual!r}] does not match [{expected!r}]."
        return this

    def assertMissing(this, paths: str | Iterable[str]) -> "Disk":
        for path in ([paths] if isinstance(paths, str) else paths):
            assert not this.exists(path), f"Found unexpected file or directory at path [{path}]."
        return this

    def assertCount(this, directory: str, count: int, recursive: bool = False) -> "Disk":
        found = len(this.files(directory, recursive))
        assert found == count, f"Directory [{directory}] has {found} files instead of {count}."
        return this

    def assertDirectoryEmpty(this, directory: str) -> "Disk":
        assert not this.files(directory) and not this.directories(directory), f"Directory [{directory}] is not empty."
        return this

    def assertDirectoryExists(this, directory: str) -> "Disk":
        assert this.directoryExists(directory), f"Directory [{directory}] does not exist."
        return this


# Async: every disk method that touches storage has an Async twin. On Disk it runs the sync method on
# a worker thread, which is right for S3, FTP, SFTP and disks of your own; LocalDisk overrides the
# ones that read or write file contents, to use aiofiles.

_DISK_IO_METHODS = ["exists", "missing", "fileExists", "fileMissing", "directoryExists", "directoryMissing", "get", "getString",
                    "json", "readStream", "size", "lastModified", "mimeType", "checksum", "put", "write", "writeStream", "putFile", "putFileAs",
                    "prepend", "append", "delete", "deleteOne", "copy", "move", "getVisibility", "setVisibility", "files",
                    "allFiles", "directories", "allDirectories", "makeDirectory", "deleteDirectory", "temporaryUrl"]


def _onWorkerThread(name: str) -> Callable:
    async def method(this: Disk, *args: Any, **kwargs: Any) -> Any:
        return await runSync(getattr(this, name), *args, **kwargs)

    method.__name__ = method.__qualname__ = name + "Async"
    method.__doc__ = f"{name}() for async code, on a worker thread."
    return method


for _name in _DISK_IO_METHODS:
    setattr(Disk, _name + "Async", _onWorkerThread(_name))


class LocalDisk(Disk):
    """A folder on this machine. The private disk is storage/app/private, the public one storage/app/public."""

    def __init__(this, config: dict[str, Any], basePath: Path | None = None) -> None:
        super().__init__(config)
        root = Path(str(config.get("root") or "storage/app"))
        if not root.is_absolute() and basePath is not None:
            root = basePath / root
        this.root = root
        this.permissions = dict(config.get("permissions") or {})
        this.visibilityDefault = str(config.get("visibility") or "private")

    def path(this, path: str = "") -> str:
        return str(this.root / _normalize(path)) if path else str(this.root)

    def _full(this, path: str) -> Path:
        return this.root / _normalize(path)

    def exists(this, path: str) -> bool:
        return this._full(path).exists()

    def fileExists(this, path: str) -> bool:
        return this._full(path).is_file()

    def directoryExists(this, path: str) -> bool:
        return this._full(path).is_dir()

    def get(this, path: str) -> bytes | None:
        target = this._full(path)
        if not target.is_file():
            return this._missingFile(path)
        return target.read_bytes()

    def _missingFile(this, path: str) -> None:
        if this.throws:
            raise FileNotFoundException(f"File [{path}] does not exist on disk [{this.name}].")
        return None

    def size(this, path: str) -> int:
        return this._full(path).stat().st_size

    def lastModified(this, path: str) -> int:
        return int(this._full(path).stat().st_mtime)

    def write(this, path: str, data: bytes, options: dict[str, Any]) -> bool:
        target = this._full(path)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        except OSError as error:
            return this._writeFailed(path, error)
        return this._afterWrite(path, options)

    def _writeFailed(this, path: str, error: OSError) -> bool:
        if this.throws:
            raise UnableToWriteFile(f"Unable to write file at [{path}]: {error}") from error
        return False

    def _afterWrite(this, path: str, options: dict[str, Any]) -> bool:
        visibility = options.get("visibility")
        if visibility:
            this.setVisibility(path, visibility)
        return True

    # Async: file contents go through aiofiles; the rest (a stat, a listing, a copy) runs on a worker thread.

    def _aiofiles(this) -> Any:
        return requirePackage("aiofiles", "Async local disk files", "aiofiles")

    async def getAsync(this, path: str) -> bytes | None:
        aiofiles = this._aiofiles()
        target = this._full(path)
        if not target.is_file():
            return this._missingFile(path)
        async with aiofiles.open(target, "rb") as file:
            return await file.read()

    async def writeAsync(this, path: str, data: bytes, options: dict[str, Any]) -> bool:
        aiofiles = this._aiofiles()
        target = this._full(path)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            async with aiofiles.open(target, "wb") as file:
                await file.write(data)
        except OSError as error:
            return this._writeFailed(path, error)
        return this._afterWrite(path, options)

    async def putAsync(this, path: str, contents: Any, options: Any = None) -> bool | str:
        if _isUpload(contents):
            return await this.putFileAsync(path, contents, options)
        return await this.writeAsync(path, _toBytes(contents), _options(options))

    async def writeStreamAsync(this, path: str, stream: Any, options: Any = None) -> bool:
        return await this.writeAsync(path, _toBytes(stream), _options(options))

    async def putFileAsync(this, path: str, file: Any = None, options: Any = None) -> str | bool:
        if file is None:
            path, file = "", path
        return await this.putFileAsAsync(path, file, _hashName(file), options)

    async def putFileAsAsync(this, path: str, file: Any, name: str | None = None, options: Any = None) -> str | bool:
        target, data, settings = _fileTarget(path, file, name, options)
        return target if await this.writeAsync(target, data, settings) else False

    async def getStringAsync(this, path: str, encoding: str = "utf-8") -> str | None:
        data = await this.getAsync(path)
        return None if data is None else data.decode(encoding)

    async def jsonAsync(this, path: str) -> Any:
        data = await this.getAsync(path)
        return None if data is None else json.loads(data.decode("utf-8"))

    async def checksumAsync(this, path: str, algorithm: str = "md5") -> str | None:
        data = await this.getAsync(path)
        return None if data is None else hashlib.new(algorithm, data).hexdigest()

    async def prependAsync(this, path: str, data: str | bytes, separator: str = "\n") -> bool:
        existing = await this.getAsync(path) if this.exists(path) else None
        return await this.writeAsync(path, _prepended(existing, _toBytes(data), separator), {})

    async def appendAsync(this, path: str, data: str | bytes, separator: str = "\n") -> bool:
        existing = await this.getAsync(path) if this.exists(path) else None
        return await this.writeAsync(path, _appended(existing, _toBytes(data), separator), {})

    def deleteOne(this, path: str) -> bool:
        target = this._full(path)
        try:
            if target.is_file():
                target.unlink()
                return True
        except OSError:
            return False
        return False

    def copy(this, source: str, target: str) -> bool:
        origin, destination = this._full(source), this._full(target)
        if not origin.is_file():
            return False
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(origin, destination)
        return True

    def move(this, source: str, target: str) -> bool:
        origin, destination = this._full(source), this._full(target)
        if not origin.exists():
            return False
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(origin), str(destination))
        return True

    def getVisibility(this, path: str) -> str:
        target = this._full(path)
        if os.name == "nt" or not target.exists():
            return this.visibilityDefault
        mode = target.stat().st_mode & 0o777
        public = this.permissions.get("file", {}).get("public", 0o644) if target.is_file() else this.permissions.get("dir", {}).get("public", 0o755)
        return "public" if mode == public or (mode & 0o004) else "private"

    def setVisibility(this, path: str, visibility: str) -> bool:
        target = this._full(path)
        if os.name == "nt" or not target.exists():
            return True
        kind = "file" if target.is_file() else "dir"
        defaults = {"file": {"public": 0o644, "private": 0o600}, "dir": {"public": 0o755, "private": 0o700}}
        mode = (this.permissions.get(kind) or {}).get(visibility, defaults[kind][visibility])
        os.chmod(target, mode)
        return True

    def files(this, directory: str = "", recursive: bool = False) -> list[str]:
        base = this._full(directory) if directory else this.root
        if not base.is_dir():
            return []
        found = base.rglob("*") if recursive else base.iterdir()
        return sorted(str(item.relative_to(this.root)).replace("\\", "/") for item in found if item.is_file())

    def directories(this, directory: str = "", recursive: bool = False) -> list[str]:
        base = this._full(directory) if directory else this.root
        if not base.is_dir():
            return []
        found = base.rglob("*") if recursive else base.iterdir()
        return sorted(str(item.relative_to(this.root)).replace("\\", "/") for item in found if item.is_dir())

    def makeDirectory(this, path: str) -> bool:
        this._full(path).mkdir(parents=True, exist_ok=True)
        return True

    def deleteDirectory(this, directory: str) -> bool:
        target = this._full(directory)
        if not target.is_dir():
            return False
        shutil.rmtree(target)
        return True

    def url(this, path: str) -> str:
        base = str(this.config.get("url") or "")
        if base:
            return f"{base.rstrip('/')}/{_normalize(path)}"
        return f"/storage/{_normalize(path)}"

    def temporaryUrl(this, path: str, expiration: Any, options: dict[str, Any] | None = None) -> str:
        builder = this.config.get("temporary_url")
        if callable(builder):
            return builder(path, expiration, options or {})
        return super().temporaryUrl(path, expiration, options)


# Amazon S3 and anything that speaks its API ---------------------------------------------------------------


def _defaultSendHttp(request: Any) -> Any:
    import urllib.error
    import urllib.request

    from venom.mail.transports import HttpResponse

    outgoing = urllib.request.Request(request.url, data=request.body or None, method=request.method, headers=request.headers)
    try:
        with urllib.request.urlopen(outgoing, timeout=60) as reply:
            return HttpResponse(reply.status, reply.read(), dict(reply.headers.items()))
    except urllib.error.HTTPError as error:
        return HttpResponse(error.code, error.read(), dict(error.headers.items()))


sendHttp: Callable[[Any], Any] = _defaultSendHttp


class S3Disk(Disk):
    """S3 over plain HTTP with SigV4, no SDK. endpoint + use_path_style_endpoint cover MinIO and friends."""

    def __init__(this, config: dict[str, Any]) -> None:
        super().__init__(config)
        this.key = str(config.get("key") or "")
        this.secret = str(config.get("secret") or "")
        this.token = config.get("token")
        this.region = str(config.get("region") or "us-east-1")
        this.bucket = str(config.get("bucket") or "")
        this.prefix = _normalize(str(config.get("root") or ""))
        this.pathStyle = bool(config.get("use_path_style_endpoint", False))
        endpoint = config.get("endpoint")
        if endpoint:
            this.endpoint = str(endpoint).rstrip("/")
        else:
            this.endpoint = f"https://s3.{this.region}.amazonaws.com"
            this.pathStyle = this.pathStyle or False
        this.options = dict(config.get("options") or {})

    # Addressing -----------------------------------------------------------------------------------

    def _key(this, path: str) -> str:
        cleaned = _normalize(path)
        return f"{this.prefix}/{cleaned}" if this.prefix and cleaned else (this.prefix or cleaned)

    def _objectUrl(this, key: str, query: dict[str, str] | None = None) -> str:
        quoted = urllib.parse.quote(key, safe="/~")
        parsed = urllib.parse.urlparse(this.endpoint)
        if this.pathStyle or not this.bucket:
            url = f"{this.endpoint}/{this.bucket}/{quoted}" if this.bucket else f"{this.endpoint}/{quoted}"
        else:
            url = f"{parsed.scheme}://{this.bucket}.{parsed.netloc}/{quoted}"
        if query:
            url += "?" + urllib.parse.urlencode(sorted(query.items()), quote_via=urllib.parse.quote)
        return url

    def _bucketUrl(this, query: dict[str, str]) -> str:
        parsed = urllib.parse.urlparse(this.endpoint)
        if this.pathStyle:
            url = f"{this.endpoint}/{this.bucket}/"
        else:
            url = f"{parsed.scheme}://{this.bucket}.{parsed.netloc}/"
        return url + "?" + urllib.parse.urlencode(sorted(query.items()), quote_via=urllib.parse.quote)

    # Signing --------------------------------------------------------------------------------------

    def _signedHeaders(this, method: str, url: str, body: bytes, extra: dict[str, str] | None = None, now: dt.datetime | None = None) -> dict[str, str]:
        parsed = urllib.parse.urlparse(url)
        now = now or dt.datetime.now(dt.timezone.utc)
        amzDate = now.strftime("%Y%m%dT%H%M%SZ")
        dateStamp = now.strftime("%Y%m%d")
        payloadHash = hashlib.sha256(body).hexdigest()
        headers = {"host": parsed.netloc, "x-amz-date": amzDate, "x-amz-content-sha256": payloadHash}
        for name, value in (extra or {}).items():
            headers[name.lower()] = value
        if this.token:
            headers["x-amz-security-token"] = str(this.token)
        signedNames = ";".join(sorted(headers))
        canonicalHeaders = "".join(f"{name}:{headers[name].strip()}\n" for name in sorted(headers))
        canonicalQuery = "&".join(sorted(parsed.query.split("&"))) if parsed.query else ""
        canonicalRequest = "\n".join([method, parsed.path or "/", canonicalQuery, canonicalHeaders, signedNames, payloadHash])
        scope = f"{dateStamp}/{this.region}/s3/aws4_request"
        stringToSign = "\n".join(["AWS4-HMAC-SHA256", amzDate, scope, hashlib.sha256(canonicalRequest.encode()).hexdigest()])
        signature = hmac.new(this._signingKey(dateStamp), stringToSign.encode(), hashlib.sha256).hexdigest()
        authorization = f"AWS4-HMAC-SHA256 Credential={this.key}/{scope}, SignedHeaders={signedNames}, Signature={signature}"
        return {**{name: value for name, value in headers.items() if name != "host"}, "Authorization": authorization}

    def _signingKey(this, dateStamp: str) -> bytes:
        def sign(key: bytes, text: str) -> bytes:
            return hmac.new(key, text.encode("utf-8"), hashlib.sha256).digest()

        return sign(sign(sign(sign(("AWS4" + this.secret).encode(), dateStamp), this.region), "s3"), "aws4_request")

    def _request(this, method: str, url: str, body: bytes = b"", extra: dict[str, str] | None = None) -> Any:
        from venom.mail.transports import HttpRequest

        headers = this._signedHeaders(method, url, body, extra)
        return sendHttp(HttpRequest(method, url, headers, body))

    # The contract ---------------------------------------------------------------------------------

    def exists(this, path: str) -> bool:
        response = this._request("HEAD", this._objectUrl(this._key(path)))
        return response.status < 300

    def directoryExists(this, path: str) -> bool:
        return bool(this._list(_normalize(path) + "/", recursive=True, limit=1)[0]) or bool(this._list(_normalize(path) + "/", recursive=False, limit=1)[1])

    def get(this, path: str) -> bytes | None:
        response = this._request("GET", this._objectUrl(this._key(path)))
        if response.status >= 300:
            if this.throws:
                raise FileNotFoundException(f"File [{path}] does not exist on disk [{this.name}] ({response.status}).")
            return None
        return response.body

    def size(this, path: str) -> int:
        response = this._request("HEAD", this._objectUrl(this._key(path)))
        return int(_header(response.headers, "content-length") or 0)

    def lastModified(this, path: str) -> int:
        from email.utils import parsedate_to_datetime

        response = this._request("HEAD", this._objectUrl(this._key(path)))
        value = _header(response.headers, "last-modified")
        return int(parsedate_to_datetime(value).timestamp()) if value else 0

    def mimeType(this, path: str) -> str | None:
        response = this._request("HEAD", this._objectUrl(this._key(path)))
        return _header(response.headers, "content-type") or super().mimeType(path)

    def write(this, path: str, data: bytes, options: dict[str, Any]) -> bool:
        extra = {"content-type": options.get("ContentType") or options.get("mimetype") or mimetypes.guess_type(path)[0] or "application/octet-stream"}
        visibility = options.get("visibility") or this.config.get("visibility")
        if visibility:
            extra["x-amz-acl"] = "public-read" if visibility == "public" else "private"
        for name, value in options.items():
            if name.lower().startswith("x-amz-") or name in ("cache-control", "content-disposition", "content-encoding"):
                extra[name.lower()] = str(value)
        response = this._request("PUT", this._objectUrl(this._key(path)), data, extra)
        if response.status >= 300:
            if this.throws:
                raise UnableToWriteFile(f"S3 refused [{path}] ({response.status}): {response.text()[:300]}")
            return False
        return True

    def deleteOne(this, path: str) -> bool:
        response = this._request("DELETE", this._objectUrl(this._key(path)))
        return response.status < 300

    def copy(this, source: str, target: str) -> bool:
        copySource = "/" + urllib.parse.quote(f"{this.bucket}/{this._key(source)}", safe="/~")
        response = this._request("PUT", this._objectUrl(this._key(target)), b"", {"x-amz-copy-source": copySource})
        return response.status < 300

    def getVisibility(this, path: str) -> str:
        response = this._request("GET", this._objectUrl(this._key(path), {"acl": ""}))
        if response.status >= 300:
            return str(this.config.get("visibility") or "private")
        return "public" if b"AllUsers" in response.body else "private"

    def setVisibility(this, path: str, visibility: str) -> bool:
        acl = "public-read" if visibility == "public" else "private"
        response = this._request("PUT", this._objectUrl(this._key(path), {"acl": ""}), b"", {"x-amz-acl": acl})
        return response.status < 300

    def _list(this, prefix: str, recursive: bool, limit: int | None = None) -> tuple[list[str], list[str]]:
        fullPrefix = this._key(prefix) if prefix else this.prefix
        if fullPrefix and not fullPrefix.endswith("/") and prefix.endswith("/"):
            fullPrefix += "/"
        files: list[str] = []
        folders: list[str] = []
        token: str | None = None
        while True:
            query = {"list-type": "2", "prefix": fullPrefix}
            if not recursive:
                query["delimiter"] = "/"
            if limit:
                query["max-keys"] = str(limit)
            if token:
                query["continuation-token"] = token
            response = this._request("GET", this._bucketUrl(query))
            if response.status >= 300:
                break
            root = ElementTree.fromstring(response.body)
            namespace = root.tag.split("}")[0] + "}" if root.tag.startswith("{") else ""
            for item in root.findall(f"{namespace}Contents"):
                key = item.findtext(f"{namespace}Key") or ""
                relative = key[len(this.prefix) + 1:] if this.prefix and key.startswith(this.prefix + "/") else key
                if relative and not relative.endswith("/"):
                    files.append(relative)
            for item in root.findall(f"{namespace}CommonPrefixes"):
                key = (item.findtext(f"{namespace}Prefix") or "").rstrip("/")
                relative = key[len(this.prefix) + 1:] if this.prefix and key.startswith(this.prefix + "/") else key
                if relative:
                    folders.append(relative)
            token = root.findtext(f"{namespace}NextContinuationToken") if (root.findtext(f"{namespace}IsTruncated") == "true") else None
            if not token or limit:
                break
        if recursive:
            seen = set()
            for file in files:
                parts = file.split("/")[:-1]
                for depth in range(1, len(parts) + 1):
                    seen.add("/".join(parts[:depth]))
            folders = sorted(seen)
        return files, folders

    def files(this, directory: str = "", recursive: bool = False) -> list[str]:
        prefix = _normalize(directory) + "/" if directory else ""
        return this._list(prefix, recursive)[0]

    def directories(this, directory: str = "", recursive: bool = False) -> list[str]:
        prefix = _normalize(directory) + "/" if directory else ""
        return this._list(prefix, recursive)[1]

    def makeDirectory(this, path: str) -> bool:
        response = this._request("PUT", this._objectUrl(this._key(path) + "/"), b"")
        return response.status < 300

    def deleteDirectory(this, directory: str) -> bool:
        for file in this.files(directory, recursive=True):
            this.deleteOne(file)
        this.deleteOne(_normalize(directory) + "/")
        return True

    def url(this, path: str) -> str:
        base = str(this.config.get("url") or "")
        if base:
            return f"{base.rstrip('/')}/{_normalize(path)}"
        return this._objectUrl(this._key(path))

    def providesTemporaryUrls(this) -> bool:
        return True

    def temporaryUrl(this, path: str, expiration: Any, options: dict[str, Any] | None = None) -> str:
        """A presigned GET URL, valid until `expiration` (seconds, a timedelta or a datetime)."""
        now = dt.datetime.now(dt.timezone.utc)
        if isinstance(expiration, dt.datetime):
            seconds = int((expiration - (now if expiration.tzinfo else now.replace(tzinfo=None))).total_seconds())
        elif isinstance(expiration, dt.timedelta):
            seconds = int(expiration.total_seconds())
        else:
            seconds = int(expiration)
        seconds = max(1, min(seconds, 604800))
        amzDate = now.strftime("%Y%m%dT%H%M%SZ")
        dateStamp = now.strftime("%Y%m%d")
        scope = f"{dateStamp}/{this.region}/s3/aws4_request"
        query = {
            "X-Amz-Algorithm": "AWS4-HMAC-SHA256",
            "X-Amz-Credential": f"{this.key}/{scope}",
            "X-Amz-Date": amzDate,
            "X-Amz-Expires": str(seconds),
            "X-Amz-SignedHeaders": "host",
        }
        if this.token:
            query["X-Amz-Security-Token"] = str(this.token)
        for name, value in (options or {}).items():
            query[name if name.startswith("response-") else f"response-{name.lower().replace('_', '-')}"] = str(value)
        url = this._objectUrl(this._key(path), query)
        parsed = urllib.parse.urlparse(url)
        canonicalRequest = "\n".join(["GET", parsed.path, "&".join(sorted(parsed.query.split("&"))), f"host:{parsed.netloc}\n", "host", "UNSIGNED-PAYLOAD"])
        stringToSign = "\n".join(["AWS4-HMAC-SHA256", amzDate, scope, hashlib.sha256(canonicalRequest.encode()).hexdigest()])
        signature = hmac.new(this._signingKey(dateStamp), stringToSign.encode(), hashlib.sha256).hexdigest()
        return f"{url}&X-Amz-Signature={signature}"


def _header(headers: dict[str, str], name: str) -> str | None:
    for key, value in (headers or {}).items():
        if key.lower() == name:
            return value
    return None


# The manager and the facade -------------------------------------------------------------------------------


class FilesystemManager:
    def __init__(this) -> None:
        this.config: dict[str, Any] = {}
        this.basePath: Path | None = None
        this.disks: dict[str, Disk] = {}
        this.customCreators: dict[str, Callable[[dict[str, Any], str], Disk]] = {}
        this.fakes: dict[str, Disk] = {}

    def configure(this, settings: dict[str, Any] | None, basePath: Path | None) -> None:
        this.config = settings if isinstance(settings, dict) else defaultConfig()
        this.basePath = basePath
        this.disks = {}
        this.fakes = {}

    def getDefaultDriver(this) -> str:
        return str(this.config.get("default") or "local")

    def getDefaultCloudDriver(this) -> str:
        return str(this.config.get("cloud") or "s3")

    def disk(this, name: str | None = None) -> Disk:
        name = name or this.getDefaultDriver()
        if name in this.fakes:
            return this.fakes[name]
        if name not in this.disks:
            this.disks[name] = this.resolve(name)
        return this.disks[name]

    def drive(this, name: str | None = None) -> Disk:
        return this.disk(name)

    def cloud(this) -> Disk:
        return this.disk(this.getDefaultCloudDriver())

    def diskConfig(this, name: str) -> dict[str, Any]:
        settings = (this.config.get("disks") or {}).get(name)
        if settings is None:
            raise ValueError(f"Disk [{name}] does not have a configured driver.")
        return dict(settings)

    def resolve(this, name: str, settings: dict[str, Any] | None = None) -> Disk:
        settings = settings if settings is not None else this.diskConfig(name)
        driver = str(settings.get("driver") or "local")
        if driver in this.customCreators:
            disk = this.customCreators[driver](settings, name)
        elif driver == "local":
            disk = LocalDisk(settings, this.basePath)
        elif driver == "s3":
            disk = S3Disk(settings)
        elif driver in ("ftp", "sftp", "scoped"):
            disk = this._createExtraDriver(driver, settings, name)
        else:
            raise ValueError(f"Driver [{driver}] is not supported.")
        if settings.get("read-only") or settings.get("readOnly"):
            from venom.storage.disks import ReadOnlyDisk

            disk.name = name
            disk = ReadOnlyDisk(disk, settings)
        disk.name = name
        return disk

    def _createExtraDriver(this, driver: str, settings: dict[str, Any], name: str) -> Disk:
        from venom.storage.disks import FtpDisk, ScopedDisk, SftpDisk

        if driver == "ftp":
            return FtpDisk(settings)
        if driver == "sftp":
            return SftpDisk(settings)
        parent = settings.get("disk")
        if not parent:
            raise ValueError(f"Scoped disk [{name}] needs a 'disk' to scope.")
        # The parent's own config, with this disk's extra options (visibility, throw) laid over it
        inner = this.resolve(str(parent), {**this.diskConfig(str(parent)), **{key: value for key, value in settings.items()
                                                                              if key not in ("driver", "disk", "prefix", "read-only", "readOnly")}})
        return ScopedDisk(inner, str(settings.get("prefix") or ""), settings)

    def build(this, config: dict[str, Any] | str) -> Disk:
        """An on-demand disk: Storage.build('/tmp/x') or Storage.build({'driver': 'local', 'root': ...})."""
        settings = {"driver": "local", "root": config} if isinstance(config, str) else dict(config)
        return this.resolve("ondemand", settings)

    def createLocalDriver(this, config: dict[str, Any], name: str = "local") -> Disk:
        return this.resolve(name, {**config, "driver": "local"})

    def createS3Driver(this, config: dict[str, Any], name: str = "s3") -> Disk:
        return this.resolve(name, {**config, "driver": "s3"})

    def extend(this, driver: str, creator: Callable[[dict[str, Any], str], Disk]) -> None:
        this.customCreators[driver] = creator

    def forgetDisk(this, names: str | Iterable[str]) -> None:
        for name in ([names] if isinstance(names, str) else names):
            this.disks.pop(name, None)

    def purge(this, name: str | None = None) -> None:
        this.forgetDisk(name or this.getDefaultDriver())

    def set(this, name: str, disk: Disk) -> None:
        disk.name = name
        this.disks[name] = disk

    def fake(this, name: str | None = None, config: dict[str, Any] | None = None, persistent: bool = False) -> Disk:
        """A fresh local disk under storage/framework/testing/disks/<name>, emptied unless persistent."""
        name = name or this.getDefaultDriver()
        root = (this.basePath or Path.cwd()) / "storage" / "framework" / "testing" / "disks" / name
        if not persistent and root.exists():
            shutil.rmtree(root)
        root.mkdir(parents=True, exist_ok=True)
        try:
            original = this.diskConfig(name)
        except ValueError:
            original = {}
        settings = {**original, **(config or {}), "driver": "local", "root": str(root)}
        settings.setdefault("url", f"/storage/{name}")
        disk = LocalDisk(settings, this.basePath)
        disk.name = name
        this.fakes[name] = disk
        return disk

    def persistentFake(this, name: str | None = None, config: dict[str, Any] | None = None) -> Disk:
        return this.fake(name, config, persistent=True)

    def restore(this) -> None:
        this.fakes = {}

    def servedDisks(this) -> list[tuple[str, Disk]]:
        """Local disks with `serve` and a url: the app serves them itself, as `php artisan serve` would."""
        served = []
        for name, settings in (this.config.get("disks") or {}).items():
            if (settings.get("driver") or "local") == "local" and settings.get("serve") and settings.get("url"):
                path = urllib.parse.urlparse(str(settings["url"])).path or "/"
                served.append((path.rstrip("/") or "/", this.disk(name)))
        return served


class StorageFacade:
    manager = FilesystemManager()

    @classmethod
    def disk(cls, name: str | None = None) -> Disk:
        return cls.manager.disk(name)

    @classmethod
    def drive(cls, name: str | None = None) -> Disk:
        return cls.manager.disk(name)

    @classmethod
    def cloud(cls) -> Disk:
        return cls.manager.cloud()

    @classmethod
    def build(cls, config: dict[str, Any] | str) -> Disk:
        return cls.manager.build(config)

    @classmethod
    def extend(cls, driver: str, creator: Callable[[dict[str, Any], str], Disk]) -> None:
        cls.manager.extend(driver, creator)

    @classmethod
    def forgetDisk(cls, names: str | Iterable[str]) -> None:
        cls.manager.forgetDisk(names)

    @classmethod
    def set(cls, name: str, disk: Disk) -> None:
        cls.manager.set(name, disk)

    @classmethod
    def fake(cls, name: str | None = None, config: dict[str, Any] | None = None) -> Disk:
        return cls.manager.fake(name, config)

    @classmethod
    def persistentFake(cls, name: str | None = None, config: dict[str, Any] | None = None) -> Disk:
        return cls.manager.persistentFake(name, config)

    @classmethod
    def restore(cls) -> None:
        cls.manager.restore()

    @classmethod
    def getDefaultDriver(cls) -> str:
        return cls.manager.getDefaultDriver()

    def __class_getitem__(cls, name: str) -> Disk:
        return cls.manager.disk(name)


def _forward(name: str) -> Callable:
    def method(cls, *args: Any, **kwargs: Any) -> Any:
        return getattr(cls.manager.disk(), name)(*args, **kwargs)

    method.__name__ = name
    return classmethod(method)


for _name in ["exists", "missing", "fileExists", "fileMissing", "directoryExists", "directoryMissing", "get", "getString", "json",
              "readStream", "size", "lastModified", "mimeType", "checksum", "put", "write", "writeStream", "putFile", "putFileAs",
              "prepend", "append", "delete", "copy", "move", "getVisibility", "setVisibility", "files", "allFiles", "directories",
              "allDirectories", "makeDirectory", "deleteDirectory", "url", "temporaryUrl", "providesTemporaryUrls", "path",
              "response", "download", "assertExists", "assertMissing", "assertCount", "assertDirectoryEmpty", "assertDirectoryExists"]:
    setattr(StorageFacade, _name, _forward(_name))

def _forwardAsync(name: str) -> Callable:
    async def method(cls, *args: Any, **kwargs: Any) -> Any:
        return await getattr(cls.manager.disk(), name)(*args, **kwargs)

    method.__name__ = name
    return classmethod(method)


for _name in _DISK_IO_METHODS:
    setattr(StorageFacade, _name + "Async", _forwardAsync(_name + "Async"))

Storage = StorageFacade


# Uploaded files store through disks, as Laravel's do --------------------------------------------------------


def _uploadOptions(options: Any) -> dict[str, Any]:
    """For an upload a bare string is the disk name, as in Laravel: store('avatars', 'public')."""
    if isinstance(options, str):
        return {"disk": options}
    return _options(options)


def _storeOn(file: Any, path: str, options: Any = None) -> str | bool:
    """UploadedFile.store('avatars', 'public') / store('avatars', {'disk': 's3', 'visibility': 'public'})."""
    settings = _uploadOptions(options)
    disk = settings.pop("disk", None)
    return Storage.disk(disk).putFile(path, file, settings)


def _storeAsOn(file: Any, path: str, name: str | None = None, options: Any = None) -> str | bool:
    if name is not None and not isinstance(name, str):
        options, name = name, None
    settings = _uploadOptions(options)
    disk = settings.pop("disk", None)
    return Storage.disk(disk).putFileAs(path, file, name or _hashName(file), settings)


def _storePubliclyOn(file: Any, path: str, options: Any = None) -> str | bool:
    settings = _uploadOptions(options)
    settings["visibility"] = "public"
    return _storeOn(file, path, settings)


def _storePubliclyAsOn(file: Any, path: str, name: str | None = None, options: Any = None) -> str | bool:
    if name is not None and not isinstance(name, str):
        options, name = name, None
    settings = _uploadOptions(options)
    settings["visibility"] = "public"
    return _storeAsOn(file, path, name, settings)


async def _storeOnAsync(file: Any, path: str, options: Any = None) -> str | bool:
    """`path = await request.file('avatar').storeAsync('avatars', 'public')`: written without blocking the event loop."""
    settings = _uploadOptions(options)
    disk = settings.pop("disk", None)
    return await Storage.disk(disk).putFileAsync(path, file, settings)


async def _storeAsOnAsync(file: Any, path: str, name: str | None = None, options: Any = None) -> str | bool:
    if name is not None and not isinstance(name, str):
        options, name = name, None
    settings = _uploadOptions(options)
    disk = settings.pop("disk", None)
    return await Storage.disk(disk).putFileAsAsync(path, file, name or _hashName(file), settings)


async def _storePubliclyOnAsync(file: Any, path: str, options: Any = None) -> str | bool:
    settings = _uploadOptions(options)
    settings["visibility"] = "public"
    return await _storeOnAsync(file, path, settings)


async def _storePubliclyAsOnAsync(file: Any, path: str, name: str | None = None, options: Any = None) -> str | bool:
    if name is not None and not isinstance(name, str):
        options, name = name, None
    settings = _uploadOptions(options)
    settings["visibility"] = "public"
    return await _storeAsOnAsync(file, path, name, settings)


def _teachUploadedFile() -> None:
    try:
        from venom_validator import UploadedFile
    except ImportError:  # pragma: no cover
        return
    UploadedFile.store = _storeOn  # type: ignore[method-assign]
    UploadedFile.storeAs = _storeAsOn  # type: ignore[method-assign]
    UploadedFile.storePublicly = _storePubliclyOn  # type: ignore[attr-defined]
    UploadedFile.storePubliclyAs = _storePubliclyAsOn  # type: ignore[attr-defined]
    UploadedFile.storeAsync = _storeOnAsync  # type: ignore[attr-defined]
    UploadedFile.storeAsAsync = _storeAsOnAsync  # type: ignore[attr-defined]
    UploadedFile.storePubliclyAsync = _storePubliclyOnAsync  # type: ignore[attr-defined]
    UploadedFile.storePubliclyAsAsync = _storePubliclyAsOnAsync  # type: ignore[attr-defined]


def defaultConfig() -> dict[str, Any]:
    from venom.support.env import env

    return {
        "default": env("FILESYSTEM_DISK", "local"),
        "cloud": env("FILESYSTEM_CLOUD", "s3"),
        "disks": {
            "local": {"driver": "local", "root": "storage/app/private", "serve": True, "throw": False},
            "public": {"driver": "local", "root": "storage/app/public", "url": str(env("APP_URL", "http://localhost:8000")).rstrip("/") + "/storage",
                       "visibility": "public", "serve": True, "throw": False},
            "s3": {"driver": "s3", "key": env("AWS_ACCESS_KEY_ID"), "secret": env("AWS_SECRET_ACCESS_KEY"), "region": env("AWS_DEFAULT_REGION", "us-east-1"),
                   "bucket": env("AWS_BUCKET"), "url": env("AWS_URL"), "endpoint": env("AWS_ENDPOINT"),
                   "use_path_style_endpoint": bool(env("AWS_USE_PATH_STYLE_ENDPOINT", False)), "throw": False},
        },
        "links": {"public/storage": "storage/app/public"},
    }


def bootStorage(app: Any) -> FilesystemManager:
    from venom.support.config import config

    Storage.manager.configure(config("filesystems"), app.basePath)
    _teachUploadedFile()
    return Storage.manager


_teachUploadedFile()

__all__ = ["Disk", "FileNotFoundException", "FilesystemManager", "LocalDisk", "S3Disk", "Storage", "StorageFacade", "UnableToWriteFile",
           "bootStorage", "defaultConfig", "sendHttp"]
