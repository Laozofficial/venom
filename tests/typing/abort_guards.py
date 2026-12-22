"""Type-checked by Pyright in CI, never run: a guard that calls `abort()` must narrow.

    pyright tests/typing
"""

from venom import abort


class LoginCode:
    def update(this, attributes: dict[str, str]) -> None: ...


def findLoginCode(email: str) -> LoginCode | None: ...


def consumableCode(email: str) -> LoginCode:
    loginCode = findLoginCode(email)

    if loginCode is None:
        abort(422, "Ask for a code first.")

    loginCode.update({"used": "yes"})
    return loginCode
