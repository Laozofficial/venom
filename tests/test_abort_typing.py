"""`abort()` always raises, so it is typed NoReturn; abortIf and abortUnless only sometimes do, so they return None."""

from typing import NoReturn, get_type_hints

from venom import abort, abortIf, abortUnless


def test_abort_is_typed_as_never_returning_so_guards_narrow():
    assert get_type_hints(abort)["return"] is NoReturn


def test_the_conditional_aborts_still_return_none():
    assert get_type_hints(abortIf)["return"] is type(None)
    assert get_type_hints(abortUnless)["return"] is type(None)
