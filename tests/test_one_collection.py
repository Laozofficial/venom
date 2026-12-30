"""venom.Collection and venomorm.Collection behave as one class, and Venom's works without VenomORM."""

import inspect

import pytest

import venom.support.collection as ours
from venom import Collection, collect

theirs = pytest.importorskip("venomorm.collection")


def test_the_two_are_the_same_source():
    def source(module):
        return inspect.getsource(module).replace("venomorm.awaitable", "venom.support.awaitable")

    assert source(ours) == source(theirs)


def test_isinstance_accepts_either():
    assert isinstance(theirs.Collection([1]), Collection) and isinstance(collect([1]), theirs.Collection)
    assert not isinstance([1], Collection) and not isinstance(None, theirs.Collection)

    class Special(Collection):
        pass

    assert isinstance(Special(), Collection) and not isinstance(collect([1]), Special)


def test_collect_keeps_the_keys_of_a_dict():
    assert collect({"a": 1, "b": 2}).map(lambda number: number * 2).all() == {"a": 2, "b": 4}
    assert collect({"a": 1}).toJson() == '{"a": 1}'
