"""The current user's type for an app that has not generated its own.

`venom model:types` writes a stub with this module's name, venom_types.pyi, into the app's
.venom/types folder. It names the user model of config/auth.py, and a type checker reads it in
place of this module. Without it the current user is app.Models.User when the app has one.

Only type checkers read this module: nothing imports it when the app runs.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from venom.auth.user_type import AuthenticatableUser

if TYPE_CHECKING:
    try:
        from app.Models.User import User as CurrentUser  # type: ignore[import-not-found, import-untyped]
    except ImportError:
        CurrentUser = AuthenticatableUser  # type: ignore[misc, assignment]
else:
    CurrentUser = AuthenticatableUser

__all__ = ["CurrentUser"]
