"""Model broadcasting: Laravel's BroadcastsEvents, in Python.

    class Post(Model, BroadcastsEvents):
        def broadcastOn(this, event):
            return [this, this.user]

Creating, updating, deleting, trashing or restoring a post now broadcasts PostCreated, PostUpdated,
PostDeleted, PostTrashed and PostRestored. A model in the list stands for its own private channel,
'private-app.Models.Post.1', and the payload carries the model.

The mixin is for VenomORM models: it registers its listeners when the model boots.
"""

from __future__ import annotations

import contextvars
from typing import Any, Callable, ClassVar

from venom.broadcasting import (
    InteractsWithSockets,
    PendingBroadcast,
    PrivateChannel,
    _asList,
    _classDefines,
    _isModel,
    _modelPath,
    broadcast,
)
from venom.contracts import ShouldBroadcast

__all__ = ["BroadcastableModelEventOccurred", "BroadcastsEvents"]

# BroadcastsEvents.withoutBroadcasting() mutes model broadcasts for the current thread or task only.
_broadcastingMuted: contextvars.ContextVar[bool] = contextvars.ContextVar("venomModelBroadcastsMuted", default=False)


class BroadcastableModelEventOccurred(InteractsWithSockets, ShouldBroadcast):
    """The event a model broadcasts about itself. Its name is the model's name and what happened
    to it, PostUpdated, and its payload is {'model': ...} unless the model says otherwise."""

    def __init__(this, model: Any, event: str) -> None:
        this.model = model
        this.connection: str | None = None
        this.queue: str | None = None
        this.afterCommit = False
        this._event = event
        this._channels: list[Any] = []

    def broadcastOn(this) -> list[Any]:
        channels = this._channels or _asList(this.model.broadcastOn(this._event))
        return [PrivateChannel(channel) if _isModel(channel) else channel for channel in channels if channel is not None]

    def broadcastAs(this) -> str:
        default = type(this.model).__name__ + this._event[:1].upper() + this._event[1:]
        if _classDefines(type(this.model), "broadcastAs"):
            return this.model.broadcastAs(this._event) or default
        return default

    def broadcastWith(this) -> dict[str, Any]:
        if _classDefines(type(this.model), "broadcastWith"):
            payload = this.model.broadcastWith(this._event)
            if payload is not None:
                return payload
        return {"model": this.model}

    def onChannels(this, channels: list[Any]) -> "BroadcastableModelEventOccurred":
        """Broadcast on these channels instead of the ones the model names."""
        this._channels = list(channels)
        return this

    def shouldBroadcastNow(this) -> bool:
        """A deleted row is gone, so a queue worker could not load it: it is broadcast at once."""
        return this._event == "deleted" and not type(this.model).usesSoftDeletes()

    def event(this) -> str:
        return this._event


class BroadcastsEvents:
    """Mix into a model, after Model: `class Post(Model, BroadcastsEvents):`. Define
    broadcastOn(event); broadcastAs(event) and broadcastWith(event) are optional."""

    # The queue connection and queue the broadcast job goes to, as Laravel names them.
    broadcastConnection: ClassVar[str | None] = None
    broadcastQueue: ClassVar[str | None] = None
    # Inside a database transaction the broadcast waits for the commit. False sends it at once.
    broadcastAfterCommit: ClassVar[bool] = True

    def __init_subclass__(cls, **options: Any) -> None:
        super().__init_subclass__(**options)
        if _classDefines(cls, "_bootIfNotBooted") and not _classDefines(cls, "_bootTraits"):
            raise RuntimeError("BroadcastsEvents needs a newer venom-orm, one that boots model mixins. "
                               "Upgrade it with: pip install -U venom-orm")

    @classmethod
    def bootBroadcastsEvents(cls) -> None:
        modelClass: Any = cls
        modelClass.created(lambda model: _send(model.broadcastCreated()))
        modelClass.updated(lambda model: _send(model.broadcastUpdated()))
        if modelClass.usesSoftDeletes():
            modelClass.softDeleted(lambda model: _send(model.broadcastTrashed()))
            modelClass.restored(lambda model: _send(model.broadcastRestored()))
        modelClass.deleted(lambda model: _send(model.broadcastDeleted()))

    @staticmethod
    def withoutBroadcasting(callback: Callable[[], Any]) -> Any:
        """Run the callback with model broadcasts turned off."""
        token = _broadcastingMuted.set(True)
        try:
            return callback()
        finally:
            _broadcastingMuted.reset(token)

    def broadcastCreated(this, channels: Any = None) -> PendingBroadcast | None:
        return this.broadcastIfBroadcastChannelsExistForEvent(this.newBroadcastableModelEvent("created"), "created", channels)

    def broadcastUpdated(this, channels: Any = None) -> PendingBroadcast | None:
        return this.broadcastIfBroadcastChannelsExistForEvent(this.newBroadcastableModelEvent("updated"), "updated", channels)

    def broadcastTrashed(this, channels: Any = None) -> PendingBroadcast | None:
        return this.broadcastIfBroadcastChannelsExistForEvent(this.newBroadcastableModelEvent("trashed"), "trashed", channels)

    def broadcastRestored(this, channels: Any = None) -> PendingBroadcast | None:
        return this.broadcastIfBroadcastChannelsExistForEvent(this.newBroadcastableModelEvent("restored"), "restored", channels)

    def broadcastDeleted(this, channels: Any = None) -> PendingBroadcast | None:
        return this.broadcastIfBroadcastChannelsExistForEvent(this.newBroadcastableModelEvent("deleted"), "deleted", channels)

    def broadcastIfBroadcastChannelsExistForEvent(this, instance: Any, event: str, channels: Any = None) -> PendingBroadcast | None:
        if _broadcastingMuted.get():
            return None
        channels = _asList(channels)
        if not channels and not _asList(this.broadcastOn(event)):
            return None
        pending = broadcast(instance.onChannels(channels))
        if getattr(instance, "afterCommit", False):
            pending.afterCommit(type(instance.model).getConnection())
        return pending

    def newBroadcastableModelEvent(this, event: str) -> BroadcastableModelEventOccurred:
        """The event that goes out. Override it to change the event, for one, to leave out the
        browser that made the change: super().newBroadcastableModelEvent(event).dontBroadcastToCurrentUser()."""
        instance = this.newBroadcastableEvent(event)
        instance.connection = this.broadcastConnection
        instance.queue = this.broadcastQueue
        instance.afterCommit = this.broadcastAfterCommit
        return instance

    def newBroadcastableEvent(this, event: str) -> BroadcastableModelEventOccurred:
        return BroadcastableModelEventOccurred(this, event)

    def broadcastOn(this, event: str) -> Any:
        """The channels the event goes out on. A model in the list is its private channel."""
        return [this]

    def broadcastChannel(this) -> str:
        """This row's channel: 'app.Models.Post.1'."""
        model: Any = this
        return f"{_modelPath(type(this))}.{model.getKey()}"

    def broadcastChannelRoute(this) -> str:
        """The pattern routes/channels.py authorizes: 'app.Models.Post.{post}'."""
        name = type(this).__name__
        return f"{_modelPath(type(this))}.{{{name[:1].lower() + name[1:]}}}"


def _send(pending: PendingBroadcast | None) -> None:
    if pending is not None:
        pending.send()
