from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine


def failing_run_coro(error: BaseException) -> Callable[..., Any]:
    """Build an `AsyncThread.run_coro` side effect that closes the coroutine it is given and raises `error`."""

    def run_coro(coro: Coroutine, *_args: Any, **_kwargs: Any) -> Any:
        coro.close()
        raise error

    return run_coro
