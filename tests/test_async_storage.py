"""Async storage: a local disk reads and writes through aiofiles, every other disk on a worker thread, Storage.fake() included."""

import asyncio
import threading

import pytest

from tests.async_fakes import hidePackage, installFakeAiofiles
from venom.storage import Disk, FilesystemManager, LocalDisk, Storage
from venom.support.asynchronous import AsyncNotInstalled


@pytest.fixture
def storage(tmp_path, monkeypatch):
    manager = FilesystemManager()
    manager.configure({"default": "local", "disks": {"local": {"driver": "local", "root": str(tmp_path / "app")}}}, tmp_path)
    monkeypatch.setattr(Storage, "manager", manager)
    return manager


async def exercise(disk) -> dict:
    out = {}
    out["put"] = await disk.putAsync("notes/a.txt", "hello")
    out["get"] = await disk.getAsync("notes/a.txt")
    out["string"] = await disk.getStringAsync("notes/a.txt")
    out["exists"] = [await disk.existsAsync("notes/a.txt"), await disk.missingAsync("notes/nope.txt")]
    out["size"] = await disk.sizeAsync("notes/a.txt")
    await disk.appendAsync("notes/a.txt", "world")
    await disk.prependAsync("notes/a.txt", "first")
    out["appended"] = await disk.getStringAsync("notes/a.txt")
    await disk.putAsync("data.json", '{"ok": true}')
    out["json"] = await disk.jsonAsync("data.json")
    out["checksum"] = await disk.checksumAsync("data.json") == disk.checksum("data.json")
    out["copy"] = await disk.copyAsync("notes/a.txt", "notes/b.txt")
    out["move"] = await disk.moveAsync("notes/b.txt", "archive/b.txt")
    out["files"] = await disk.filesAsync("notes")
    out["allFiles"] = await disk.allFilesAsync()
    out["putFileAs"] = await disk.putFileAsAsync("uploads", b"PNG", "avatar.png")
    out["delete"] = [await disk.deleteAsync(["archive/b.txt", "uploads/avatar.png"]), await disk.existsAsync("archive/b.txt")]
    out["missing"] = await disk.getAsync("nothing.txt")
    return out


def checkExercise(out):
    assert out["put"] is True and out["get"] == b"hello" and out["string"] == "hello" and out["exists"] == [True, True]
    assert out["size"] == 5 and out["appended"] == "first\nhello\nworld" and out["json"] == {"ok": True} and out["checksum"]
    assert out["copy"] is True and out["move"] is True and out["files"] == ["notes/a.txt"]
    assert out["allFiles"] == ["archive/b.txt", "data.json", "notes/a.txt"]
    assert out["putFileAs"] == "uploads/avatar.png" and out["delete"] == [True, False] and out["missing"] is None


def test_the_local_disk_reads_and_writes_through_aiofiles(storage, monkeypatch):
    opened = installFakeAiofiles(monkeypatch)
    checkExercise(asyncio.run(exercise(Storage.disk())))
    modes = {mode for _path, mode in opened}
    assert modes == {"rb", "wb"} and any(path.endswith("a.txt") for path, _mode in opened)


def test_storage_fake_works_in_async_code(storage, monkeypatch):
    installFakeAiofiles(monkeypatch)
    Storage.fake("avatars")

    async def scenario():
        await Storage.disk("avatars").putAsync("1.png", b"PNG")
        return await Storage.disk("avatars").getAsync("1.png")

    assert asyncio.run(scenario()) == b"PNG"
    Storage.disk("avatars").assertExists("1.png", b"PNG")


def test_the_facade_forwards_async_calls_to_the_default_disk(storage, monkeypatch):
    installFakeAiofiles(monkeypatch)

    async def scenario():
        await Storage.putAsync("hello.txt", "hi")
        return await Storage.getStringAsync("hello.txt"), await Storage.existsAsync("hello.txt")

    assert asyncio.run(scenario()) == ("hi", True)
    Storage.assertExists("hello.txt", "hi")


def test_a_local_disk_without_aiofiles_names_the_package(storage, monkeypatch):
    hidePackage(monkeypatch, "aiofiles")
    with pytest.raises(AsyncNotInstalled) as raised:
        asyncio.run(Storage.putAsync("x.txt", "x"))
    assert raised.value.package == "aiofiles" and "venom install:async" in str(raised.value)


def test_other_disks_run_on_a_worker_thread():
    class MemoryDisk(Disk):
        """A disk of your own, with no async methods: the Async twins come for free."""

        def __init__(this):
            super().__init__({})
            this.items = {}
            this.threads = set()

        def exists(this, path):
            return path in this.items

        def get(this, path):
            this.threads.add(threading.get_ident())
            return this.items.get(path)

        def write(this, path, data, options):
            this.threads.add(threading.get_ident())
            this.items[path] = data
            return True

        def deleteOne(this, path):
            return this.items.pop(path, None) is not None

        def size(this, path):
            return len(this.items[path])

        def files(this, directory="", recursive=False):
            return sorted(this.items)

    disk = MemoryDisk()

    async def scenario():
        await disk.putAsync("a.txt", "abc")
        await disk.appendAsync("a.txt", "def")
        return [await disk.getStringAsync("a.txt"), await disk.sizeAsync("a.txt"), await disk.moveAsync("a.txt", "b.txt"),
                await disk.filesAsync()]

    assert asyncio.run(scenario()) == ["abc\ndef", 7, True, ["b.txt"]]
    assert disk.threads and threading.get_ident() not in disk.threads


def test_a_local_disk_that_throws_still_throws_in_async_code(tmp_path, monkeypatch):
    from venom.storage import FileNotFoundException

    installFakeAiofiles(monkeypatch)
    disk = LocalDisk({"root": str(tmp_path), "throw": True})
    with pytest.raises(FileNotFoundException):
        asyncio.run(disk.getAsync("missing.txt"))


def test_uploaded_files_store_from_async_code(storage, monkeypatch):
    installFakeAiofiles(monkeypatch)
    from venom_validator import UploadedFile

    Storage.fake("public")
    upload = UploadedFile("avatar.png", b"PNG-BYTES", "image/png")

    async def scenario():
        hashed = await upload.storeAsync("avatars", "public")
        named = await upload.storeAsAsync("avatars", "ada.png", "public")
        public = await upload.storePubliclyAsAsync("shared", "ada.png", {"disk": "public"})
        return hashed, named, public

    hashed, named, public = asyncio.run(scenario())
    disk = Storage.disk("public")
    assert hashed.startswith("avatars/") and hashed.endswith(".png")
    assert named == "avatars/ada.png" and public == "shared/ada.png"
    disk.assertExists([hashed, named, public], b"PNG-BYTES")


def test_read_stream_async_reads_on_a_worker_thread(storage):
    Storage.disk().put("notes/a.txt", "streamed")

    async def scenario():
        stream = await Storage.readStreamAsync("notes/a.txt")
        return stream.read()

    assert asyncio.run(scenario()) == b"streamed"
