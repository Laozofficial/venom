"""check:async lists the calls in async code that do I/O without await, before they run."""

import io

from venom_console import Application as ConsoleApplication
from venom.console.commands.check_async import CheckAsyncCommand, awaitableNames, findMissingAwaits
from venom_console.output import Output

NAMES = awaitableNames()

CONTROLLER = '''
from venom import ctx
from venom.cache import Cache
from venom.storage import Storage
from app.Models.User import User


class ReportController:
    async def show(this, request: ctx.Request, user):
        data = await request.validate({"title": "required"})
        found = User.find(1)                               # 11: not awaited
        await user.save()
        user.refresh()                                     # 13: not awaited
        latest = await User.where("active", True).latest().first()
        settings = {"a": 1}
        settings.get("a")                                  # a dict: fine
        Cache.put("seen", True, 60)                        # 17: not awaited
        name = (await Storage.get("name.txt")).decode()
        together = await asyncio.gather(User.count(), Storage.size("a.txt"))
        with syncCode():
            User.count()                                   # sync on purpose: fine
        return request.file("avatar").store("avatars")     # 22: not awaited

    def sync(this, request: ctx.Request):
        return User.find(1)                                # sync code: fine

    async def nested(this):
        def helper():
            return User.first()                            # a sync helper: fine
        return [post async for post in User.cursor()]
'''


def test_the_unawaited_calls_are_listed_with_their_lines():
    findings = findMissingAwaits(CONTROLLER, "app/Http/Controllers/ReportController.py", NAMES)
    assert [(finding.line, finding.call) for finding in findings] == [
        (11, "User.find"),
        (13, "user.refresh"),
        (17, "Cache.put"),
        (22, "request.file(...).store"),
    ]
    assert str(findings[0]) == "app/Http/Controllers/ReportController.py:11  User.find() is not awaited"


def test_the_names_come_from_what_venom_and_venomorm_let_you_await():
    assert {"find", "paginate", "save", "validate", "put", "send", "attempt", "store", "dispatchSync"} <= NAMES
    assert "where" not in NAMES and "with_" not in NAMES


def test_the_command_reports_and_fails(project):
    (project / "app/Http/Controllers/ReportController.py").write_text(CONTROLLER, encoding="utf-8")
    stream = io.StringIO()
    console = ConsoleApplication("Test", "0", Output(stream, stream, color=False))
    console._discovered = True
    console.add(CheckAsyncCommand)
    assert console.run(["check:async"]) == 1
    output = stream.getvalue()
    assert "app/Http/Controllers/ReportController.py:11  User.find() is not awaited" in output
    assert "4 calls in async code are not awaited" in output

    (project / "app/Http/Controllers/ReportController.py").write_text("async def fine():\n    return 1\n", encoding="utf-8")
    stream.truncate(0)
    assert console.run(["check:async", "app"]) == 0
    assert "Every call that does I/O in async code is awaited." in stream.getvalue()


def test_check_async_is_a_registered_framework_command():
    from venom.console.commands.registry import FRAMEWORK_COMMANDS

    assert FRAMEWORK_COMMANDS["check:async"] == "venom.console.commands.check_async:CheckAsyncCommand"


def test_plain_calls_that_share_a_name_with_an_awaited_one_are_left_alone():
    source = '''
async def handle(this, request, next):
    context().set("team", team)
    data = Http.get(url).throw().json()
    expression = DB.raw("count(*) as total")
    title = request.validated("title")
    request.session().invalidate()                 # 7: not awaited
    Storage.json("settings.json")                  # 8: not awaited
    Cache.set("k", 1)                              # 9: not awaited
'''
    findings = findMissingAwaits(source, "app/middleware.py", NAMES)
    assert [(finding.line, finding.call) for finding in findings] == [
        (4, "Http.get"),
        (7, "request.session(...).invalidate"),
        (8, "Storage.json"),
        (9, "Cache.set"),
    ]
