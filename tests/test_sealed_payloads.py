"""What leaves the process is signed, and a queued model is read again by the worker."""

import base64
import pickle

import pytest

from tests.test_queue import useSqlite, write

MODELS = """
from venom import Job
from venom.contracts import ShouldBeEncrypted, ShouldBeUnique
from venomorm import Model, SoftDeletes

ran = []

class Author(Model):
    guarded = []
    hidden = ['password']

    def posts(this):
        return this.hasMany(Post)

class Post(Model, SoftDeletes):
    guarded = []

    def author(this):
        return this.belongsTo(Author)

class Greet(Job):
    tries = 3

    def __init__(this, author):
        this.author = author

    def handle(this):
        ran.append((this.author.name, this.author.relationLoaded('posts')))

class GreetIfThere(Greet, ShouldBeUnique):
    deleteWhenMissingModels = True

    def uniqueId(this):
        return 'one'

class Secret(Greet, ShouldBeEncrypted):
    pass

class Publish(Job):
    def __init__(this, posts, again):
        this.posts = posts
        this.again = again

    def handle(this):
        ran.append(([post.title for post in this.posts], this.posts[0] is not None, this.again is this.posts))
"""


@pytest.fixture
def queue(project):
    from venom.support.project import bootApplication

    useSqlite(project)
    write(project, "config/queue.py", "config = {'default': 'database', 'connections': {'database': {'driver': 'database', 'table': 'jobs'}}, "
                                      "'failed': {'driver': 'array'}}\n")
    write(project, "app/Jobs/Models.py", MODELS)
    bootApplication()
    from venomorm import Schema

    with Schema.create("jobs") as table:
        table.id()
        table.string("queue")
        table.longText("payload")
        table.integer("attempts").default(0)
        table.integer("reserved_at").nullable()
        table.integer("available_at")
        table.integer("created_at")
    with Schema.create("authors") as table:
        table.id()
        table.string("name")
        table.string("password").nullable()
        table.timestamps()
    with Schema.create("posts") as table:
        table.id()
        table.integer("author_id")
        table.string("title")
        table.softDeletes()
        table.timestamps()
    from app.Jobs import Models

    Models.ran.clear()
    return Models


def work():
    from venom.queue import Queue, WorkerOptions

    worker = Queue.manager.worker()
    while worker.runNextJob(None, None, WorkerOptions(maxTries=1)):
        pass


def command():
    import json

    from venomorm import DB

    return json.loads(DB.table("jobs").value("payload"))["data"]["command"]


def failures():
    from venom.queue import Queue

    return [str(entry["exception"]) for entry in Queue.manager.failedProvider().all()]


def test_a_queued_model_is_stored_by_key_and_read_again(queue):
    author = queue.Author.create({"name": "Ada", "password": "a-secret-hash"})
    queue.Post.create({"author_id": author.id, "title": "One"})
    queue.Greet.dispatch(author.load("posts"))
    assert b"a-secret-hash" not in base64.b64decode(command()) and b"Ada" not in base64.b64decode(command())
    queue.Author.query().update({"name": "Grace"})
    work()
    assert queue.ran == [("Grace", True)]


def test_a_collection_is_read_with_one_query_and_leaves_out_rows_that_are_gone(queue):
    from venomorm import DB

    for title in ("One", "Two", "Three"):
        queue.Post.create({"author_id": 1, "title": title})
    posts = queue.Post.orderBy("id", "desc").get()
    queue.Publish.dispatch(posts, posts)
    queue.Post.where("title", "Two").forceDelete()
    queue.Post.where("title", "One").delete()  # in the trash, and still read
    DB.connection().enableQueryLog()
    work()
    assert queue.ran == [(["Three", "One"], True, True)]
    assert len([entry for entry in DB.connection().getQueryLog() if "from \"posts\"" in str(entry)]) == 1


def test_a_job_whose_model_is_gone_fails_at_once_or_is_dropped(queue):
    from venomorm import DB

    author = queue.Author.create({"name": "Ada"})
    queue.Greet.dispatch(author)
    author.delete()
    work()
    assert queue.ran == [] and DB.table("jobs").count() == 0
    assert len(failures()) == 1 and "No query results for model [Author]" in failures()[0]

    for _ in range(2):  # the second one is only queued when the first gave its lock back
        author = queue.Author.create({"name": "Ada"})
        queue.GreetIfThere.dispatch(author)
        assert DB.table("jobs").count() == 1
        author.delete()
        work()
    assert len(failures()) == 1 and DB.table("jobs").count() == 0


def test_a_model_that_was_never_saved_travels_whole(queue):
    queue.Greet.dispatch(queue.Author({"name": "Draft"}))
    work()
    assert queue.ran == [("Draft", False)]


def test_a_changed_or_foreign_payload_never_runs(queue, monkeypatch):
    import json

    from venomorm import DB

    author = queue.Author.create({"name": "Ada"})
    queue.Greet.dispatch(author)
    payload = json.loads(DB.table("jobs").value("payload"))
    payload["data"]["command"] = base64.b64encode(pickle.dumps(queue.Greet(None))).decode()
    DB.table("jobs").update({"payload": json.dumps(payload)})
    work()
    assert queue.ran == [] and "no signature" in failures()[0]

    # The jobs an older version queued may run while the app is being upgraded
    monkeypatch.setenv("APP_ACCEPT_UNSIGNED", "true")
    queue.Greet.dispatch(author)
    payload["data"]["command"] = base64.b64encode(pickle.dumps(queue.Greet(queue.Author({"name": "Old"})))).decode()
    DB.table("jobs").update({"payload": json.dumps(payload)})
    work()
    assert queue.ran == [("Old", False)]


def test_a_new_app_key_keeps_queued_jobs_when_the_old_one_is_listed(monkeypatch):
    from venom.support import sealed

    settings = {"app.key": "old-key"}
    monkeypatch.setattr(sealed, "_setting", lambda name, variable: settings.get(name))
    stored = sealed.dumps({"a": 1}, "queue")
    settings["app.key"] = "new-key"
    with pytest.raises(sealed.InvalidPayload, match="APP_PREVIOUS_KEYS"):
        sealed.loads(stored, "queue")
    settings["app.previous_keys"] = ["old-key"]
    assert sealed.loads(stored, "queue") == {"a": 1}
    with pytest.raises(sealed.InvalidPayload):
        sealed.loads(stored, "cache")  # signed for the queue, so no use anywhere else


def test_an_encrypted_job_and_a_chain_carry_models_too(queue):
    from venom import Bus

    author = queue.Author.create({"name": "Ada"})
    Bus.chain([queue.Secret(author), queue.Greet(author)]).dispatch()
    work()
    assert queue.ran == [("Ada", False), ("Ada", False)]


def test_a_cached_value_somebody_else_wrote_is_a_miss(project, tmp_path):
    from venom.cache.stores import FileStore
    from venom.support.project import bootApplication

    bootApplication()
    store = FileStore({"path": str(tmp_path / "cache")}, tmp_path)
    store.put("greeting", {"text": "hello"}, 60)
    assert store.get("greeting") == {"text": "hello"}
    file = next(path for path in (tmp_path / "cache").rglob("*") if path.is_file() and b"hello" in path.read_bytes())
    file.write_bytes(file.read_bytes().replace(b"hello", b"jello"))
    assert store.get("greeting") is None
