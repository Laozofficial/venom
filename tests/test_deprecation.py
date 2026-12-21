import asyncio
import warnings

import pytest

from venom.support.decorators import public
from venom.support.deprecation import (
    VenomDeprecationWarning, deprecated, deprecatedAlias, deprecationMessage, warnDeprecated)


def test_the_message_says_since_when_until_when_and_what_to_use():
    assert deprecationMessage("slugify()", "0.1.0", "0.2.0", "Str.slug()") == (
        "slugify() is deprecated since Venom 0.1.0 and will be removed in 0.2.0. Use Str.slug() instead.")
    assert deprecationMessage("Model.raw()", "0.1.0", package="VenomORM") == (
        "Model.raw() is deprecated since VenomORM 0.1.0.")


def test_a_deprecated_function_still_works_and_warns():
    @deprecated(since="0.1.0", removedIn="0.2.0", use="double()")
    def twice(number):
        return number * 2

    with pytest.warns(VenomDeprecationWarning, match=r"twice\(\) is deprecated since Venom 0.1.0"):
        assert twice(4) == 8
    assert twice.__deprecated__ == {"since": "0.1.0", "removedIn": "0.2.0", "use": "double()"}


def test_the_warning_points_at_the_callers_line():
    @deprecated(since="0.1.0")
    def old():
        return 1

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        old()
    assert caught[0].filename == __file__


def test_a_deprecated_coroutine_stays_awaitable():
    @deprecated(since="0.1.0", use="fetch()")
    async def load():
        return "loaded"

    assert asyncio.iscoroutinefunction(load)
    with pytest.warns(VenomDeprecationWarning):
        assert asyncio.run(load()) == "loaded"


def test_a_deprecated_method_keeps_the_marks_of_other_decorators():
    class Report:
        @deprecated(since="0.1.0", use="Report.render()")
        @public
        def build(this):
            return "built"

    assert Report.build.__visibility__ == "public"
    with pytest.warns(VenomDeprecationWarning, match=r"Report.build\(\) is deprecated"):
        assert Report().build() == "built"


def test_a_deprecated_class_warns_when_made_but_its_subclasses_do_not():
    @deprecated(since="0.1.0", removedIn="0.2.0", use="NewClient")
    class OldClient:
        def __init__(this, url):
            this.url = url

    class MyClient(OldClient):
        pass

    with pytest.warns(VenomDeprecationWarning, match="OldClient is deprecated"):
        assert OldClient("https://a.test").url == "https://a.test"
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        MyClient("https://b.test")


def test_an_alias_keeps_an_old_name_working():
    def find(key):
        return f"found {key}"

    findAsync = deprecatedAlias("findAsync", find, since="0.1.0", removedIn="0.2.0")
    with pytest.warns(VenomDeprecationWarning, match=r"findAsync\(\) is deprecated .* Use find\(\) instead."):
        assert findAsync(1) == "found 1"


def test_a_deprecated_option_can_warn_by_hand():
    def connect(timeout=None, seconds=None):
        if timeout is not None:
            warnDeprecated("The timeout option", since="0.1.0", use="seconds")
            seconds = timeout
        return seconds

    with pytest.warns(VenomDeprecationWarning, match="The timeout option is deprecated") as record:
        assert connect(timeout=5) == 5
    assert record[0].filename == __file__


def test_it_is_a_deprecation_warning_so_python_filters_it_as_one():
    assert issubclass(VenomDeprecationWarning, DeprecationWarning)
