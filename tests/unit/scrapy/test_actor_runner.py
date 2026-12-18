from __future__ import annotations

import asyncio
from unittest.mock import Mock

import pytest
import scrapy.utils.reactor
import twisted.internet
import twisted.internet.task
from twisted.internet.asyncioreactor import AsyncioSelectorReactor
from twisted.internet.error import ReactorAlreadyInstalledError
from twisted.internet.selectreactor import SelectReactor

from apify.scrapy import _detection, run_scrapy_actor


@pytest.fixture
def react(monkeypatch: pytest.MonkeyPatch) -> Mock:
    """Replace Twisted's `react`, so no reactor starts, and restore the detection flag that `run_scrapy_actor` sets."""
    react = Mock()
    monkeypatch.setattr(twisted.internet.task, 'react', react)
    monkeypatch.setattr(_detection, '_running_in_scrapy', False)
    return react


async def _actor_main() -> str:
    return 'finished'


def _run_started_coroutine(react: Mock) -> object:
    """Call the function `run_scrapy_actor` passed to `react` and return what the coroutine resolved to."""
    (start,) = react.call_args.args

    async def run() -> object:
        deferred = start(Mock())
        return await deferred.asFuture(asyncio.get_running_loop())

    return asyncio.run(run())


def test_run_scrapy_actor_installs_asyncio_reactor_and_runs_coroutine(
    monkeypatch: pytest.MonkeyPatch,
    react: Mock,
) -> None:
    """The asyncio reactor is installed, the run is marked as Scrapy, and the coroutine runs inside `react`."""
    install_reactor = Mock()
    monkeypatch.setattr(scrapy.utils.reactor, 'install_reactor', install_reactor)

    run_scrapy_actor(_actor_main())

    install_reactor.assert_called_once_with('twisted.internet.asyncioreactor.AsyncioSelectorReactor')
    assert _detection.is_running_in_scrapy() is True
    assert _run_started_coroutine(react) == 'finished'


def test_run_scrapy_actor_accepts_already_installed_asyncio_reactor(
    monkeypatch: pytest.MonkeyPatch,
    react: Mock,
) -> None:
    """An `AsyncioSelectorReactor` installed earlier is used as it is."""
    monkeypatch.setattr(scrapy.utils.reactor, 'install_reactor', Mock(side_effect=ReactorAlreadyInstalledError))
    monkeypatch.setattr(
        twisted.internet, 'reactor', AsyncioSelectorReactor.__new__(AsyncioSelectorReactor), raising=False
    )

    run_scrapy_actor(_actor_main())

    assert _run_started_coroutine(react) == 'finished'


def test_run_scrapy_actor_rejects_already_installed_non_asyncio_reactor(
    monkeypatch: pytest.MonkeyPatch,
    react: Mock,
) -> None:
    """A different reactor installed earlier raises `RuntimeError` and the Actor coroutine does not start."""
    monkeypatch.setattr(scrapy.utils.reactor, 'install_reactor', Mock(side_effect=ReactorAlreadyInstalledError))
    monkeypatch.setattr(twisted.internet, 'reactor', SelectReactor.__new__(SelectReactor), raising=False)
    coro = _actor_main()

    try:
        with pytest.raises(RuntimeError, match='it is not AsyncioSelectorReactor'):
            run_scrapy_actor(coro)
    finally:
        coro.close()

    react.assert_not_called()
