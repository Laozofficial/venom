"""Model broadcasting: a model with BroadcastsEvents broadcasts its own created, updated, deleted,
trashed and restored events, and Broadcast.channel takes a model class."""

import json
import sys
import types

import pytest
from venomorm import DB, Model, Schema, SoftDeletes

from venom import Broadcast, BroadcastsEvents, Channel, PrivateChannel
from venom.broadcasting import BroadcastableModelEventOccurred, manager, modelChannel, modelChannelRoute, socketSignature

HERE = "tests.test_model_broadcasting"


@pytest.fixture(autouse=True)
def database():
    config, connections = DB._config, DB._connections
    DB._connections = {}
    DB.configure({"default": "sqlite", "connections": {"sqlite": {"driver": "sqlite", "database": ":memory:"}}})
    with Schema.create("authors") as table:
        table.id()
        table.string("name")
        table.timestamps()
    with Schema.create("posts") as table:
        table.id()
        table.unsignedBigInteger("author_id").nullable()
        table.string("title")
        table.timestamps()
    with Schema.create("comments") as table:
        table.id()
        table.string("body")
        table.timestamps()
        table.softDeletes()
    yield
    for connection in list(DB._connections.values()):
        connection.disconnect()
    DB._config, DB._connections = config, connections
    manager.restore()
    manager.purge()
    manager.registry.reset()


class Author(Model):
    fillable = ["name"]


class Post(Model, BroadcastsEvents):
    fillable = ["title", "author_id"]

    def author(this):
        return this.belongsTo(Author)

    def broadcastOn(this, event):
        return [this, this.author]


class Comment(Model, SoftDeletes, BroadcastsEvents):
    fillable = ["body"]

    def broadcastOn(this, event):
        return [] if event == "updated" else [Channel("comments")]

    def broadcastAs(this, event):
        return "comment.gone" if event == "deleted" else None

    def broadcastWith(this, event):
        return {"id": this.id, "what": event} if event == "trashed" else None


class Note(Model, BroadcastsEvents):
    table = "posts"
    fillable = ["title"]
    broadcastConnection = "redis"
    broadcastQueue = "broadcasts"

    def broadcastOn(this, event):
        return [Channel("notes")]

    def newBroadcastableModelEvent(this, event):
        return super().newBroadcastableModelEvent(event).dontBroadcastToCurrentUser()


class Draft(Model, BroadcastsEvents):
    table = "posts"
    fillable = ["title"]
    broadcastAfterCommit = False

    def broadcastOn(this, event):
        return [Channel("drafts")]


def names(fake):
    return [item["event"] for item in fake.sent]


def test_a_model_broadcasts_what_happens_to_it():
    fake = Broadcast.fake()
    author = Author.create({"name": "Ada"})
    post = Post.create({"title": "First", "author_id": author.id})
    post.update({"title": "Second"})
    post.delete()
    assert names(fake) == ["PostCreated", "PostUpdated", "PostDeleted"]
    created = fake.broadcasted("PostCreated")[0]
    assert created["channels"] == [f"private-{HERE}.Post.{post.id}", f"private-{HERE}.Author.{author.id}"]
    assert created["payload"]["model"]["title"] == "First" and created["socket"] is None
    assert fake.broadcasted("PostUpdated")[0]["payload"]["model"]["title"] == "Second"
    fake.assertBroadcastedOn(PrivateChannel(post), "PostDeleted")


def test_a_model_without_the_mixin_broadcasts_nothing():
    fake = Broadcast.fake()
    Author.create({"name": "Ada"}).update({"name": "Grace"})
    fake.assertNothingBroadcasted()


def test_soft_deleting_models_broadcast_trashed_and_restored():
    fake = Broadcast.fake()
    comment = Comment.create({"body": "Hello"})
    comment.update({"body": "Edited"})
    comment.delete()
    comment.restore()
    # an update names no channels, so neither the edit nor the save inside restore() goes out
    assert names(fake) == ["CommentCreated", "CommentTrashed", "comment.gone", "CommentRestored"]
    assert fake.broadcasted("CommentTrashed")[0]["payload"] == {"id": comment.id, "what": "trashed"}
    assert fake.broadcasted("CommentRestored")[0]["payload"]["model"]["body"] == "Edited"
    fake.assertBroadcastedOn("comments", "CommentCreated")


def test_channel_names_follow_the_model():
    fake = Broadcast.fake()
    post = Post.create({"title": "First"})
    # no author yet: the missing model is left out of the channels
    assert fake.sent[0]["channels"] == [f"private-{HERE}.Post.{post.id}"]
    assert post.broadcastChannel() == f"{HERE}.Post.{post.id}"
    assert post.broadcastChannelRoute() == f"{HERE}.Post.{{post}}"
    assert str(PrivateChannel(post)) == f"private-{HERE}.Post.{post.id}"
    author = Author.create({"name": "Ada"})
    assert modelChannel(author) == f"{HERE}.Author.{author.id}"
    assert modelChannelRoute(Author) == f"{HERE}.Author.{{author}}"


def test_broadcasts_wait_for_the_commit_and_a_rollback_drops_them():
    fake = Broadcast.fake()
    with DB.transaction():
        post = Post.create({"title": "Held"})
        post.update({"title": "Still held"})
        fake.assertNothingBroadcasted()
    assert names(fake) == ["PostCreated", "PostUpdated"]

    fake.sent.clear()
    with pytest.raises(RuntimeError):
        with DB.transaction():
            Post.create({"title": "Never"})
            raise RuntimeError("undo")
    fake.assertNothingBroadcasted()
    assert Post.where("title", "Never").doesntExist()


def test_broadcast_after_commit_can_be_turned_off():
    fake = Broadcast.fake()
    with DB.transaction():
        Draft.create({"title": "Now"})
        assert names(fake) == ["DraftCreated"]


def test_the_event_can_leave_out_the_current_browser(monkeypatch):
    fake = Broadcast.fake()
    monkeypatch.setattr("venom.broadcasting.currentSocketId", lambda: "111.222")
    note = Note.create({"title": "Mine"})
    assert fake.sent[0]["socket"] == "111.222"
    event = note.newBroadcastableModelEvent("updated")
    assert isinstance(event, BroadcastableModelEventOccurred) and event.event() == "updated"
    assert (event.connection, event.queue, event.afterCommit) == ("redis", "broadcasts", True)


def test_broadcasting_by_hand_takes_channels_and_to_others(monkeypatch):
    fake = Broadcast.fake()
    monkeypatch.setattr("venom.broadcasting.currentSocketId", lambda: "5.6")
    post = BroadcastsEvents.withoutBroadcasting(lambda: Post.create({"title": "Quiet"}))
    fake.assertNothingBroadcasted()
    post.broadcastUpdated(Channel("feed")).toOthers()
    assert fake.sent == [{"channels": ["feed"], "event": "PostUpdated", "socket": "5.6",
                          "payload": {"model": json.loads(post.toJson())}}]


def test_muted_model_events_broadcast_nothing():
    fake = Broadcast.fake()
    Model.withoutEvents(lambda: Post.create({"title": "Silent"}))
    Post.first().saveQuietly()
    fake.assertNothingBroadcasted()


def test_model_broadcasts_go_through_the_queue_except_a_delete(monkeypatch):
    pushed = []

    class Connection:
        def __init__(this, name):
            this.name = name

        def push(this, job, data=None, queue=None):
            pushed.append((this.name, queue, job))

    monkeypatch.setattr("venom.queue.Queue.connection", classmethod(lambda cls, name=None: Connection(name)))
    recorded = []
    manager.extend("memory", lambda config: type("Memory", (), {"broadcast": lambda this, *sent: recorded.append(sent)})())
    monkeypatch.setattr(manager, "getDefaultDriver", lambda: "memory")
    note = Note.create({"title": "Queued"})
    assert [(name, queue, type(job).__name__) for name, queue, job in pushed] == [("redis", "broadcasts", "BroadcastEvent")]
    assert recorded == []
    pushed[0][2].handle()
    assert recorded[0][:2] == (["notes"], "NoteCreated")
    note.delete()
    assert len(pushed) == 1 and recorded[1][:2] == (["notes"], "NoteDeleted")


def test_a_queued_model_broadcast_survives_the_trip_through_the_queue(monkeypatch):
    from venom.broadcasting import BroadcastEvent
    from venom.queue import serializeJob, unserializeJob

    # An app booted by an earlier test forgets the tests package; a pickled job names this module.
    module = types.ModuleType(__name__)
    module.__dict__.update(globals())
    monkeypatch.setitem(sys.modules, __name__, module)
    fake = Broadcast.fake()
    author = Author.create({"name": "Ada"})
    post = BroadcastsEvents.withoutBroadcasting(lambda: Post.create({"title": "First", "author_id": author.id}))
    event = post.newBroadcastableModelEvent("updated")
    assert len(event.broadcastOn()) == 2 and post.relationLoaded("author")
    job = unserializeJob(serializeJob(BroadcastEvent(event)))
    job.handle()
    sent = fake.broadcasted("PostUpdated")[0]
    assert sent["channels"] == [f"private-{HERE}.Post.{post.id}", f"private-{HERE}.Author.{author.id}"]
    assert sent["payload"]["model"]["author"]["name"] == "Ada"


# Channel authorization ---------------------------------------------------------------------------------

class FakeRequest:
    def __init__(this, user, channel):
        this._user = user
        this.values = {"channel_name": channel, "socket_id": "1234.1234"}

    def input(this, key, default=None):
        return this.values.get(key, default)

    def user(this, guard=None):
        return this._user


def authorize(monkeypatch, user, channel):
    monkeypatch.setattr(manager, "_authSettings", lambda: {"key": "app-key", "secret": "app-secret"})
    answer = manager.auth(FakeRequest(user, channel))
    return answer.status_code, json.loads(answer.body)


def test_a_channel_registered_with_a_model_class_receives_the_row(monkeypatch):
    Broadcast.fake()
    ada = Author.create({"name": "Ada"})
    grace = Author.create({"name": "Grace"})
    post = Post.create({"title": "First", "author_id": ada.id})
    seen = []

    def owns(user, post):
        seen.append(post)
        return user.id == post.author_id

    Broadcast.channel(Post, owns)
    channel = str(PrivateChannel(post))
    status, body = authorize(monkeypatch, ada, channel)
    assert status == 200 and isinstance(seen[0], Post) and seen[0].id == post.id
    assert body["auth"] == "app-key:" + socketSignature("app-secret", "1234.1234", channel)
    assert authorize(monkeypatch, grace, channel)[0] == 403
    # no such row: refused without asking the callback
    assert authorize(monkeypatch, ada, f"private-{HERE}.Post.999")[0] == 403 and len(seen) == 2
