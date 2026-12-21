from __future__ import annotations

import logging
from typing import TYPE_CHECKING
from unittest.mock import Mock

import pytest
from scrapy.settings import Settings
from scrapy.utils import log as scrapy_logging

from apify.log import ActorLogFormatter
from apify.scrapy import _logging_config, initialize_logging

if TYPE_CHECKING:
    from collections.abc import Iterator

_CONFIGURED_LOGGERS = [None, 'apify', 'apify_client', 'scrapy', 'filelock', 'protego', 'twisted']


@pytest.fixture
def scrapy_configure_logging(monkeypatch: pytest.MonkeyPatch) -> Iterator[Mock]:
    """Replace Scrapy's `configure_logging` and restore the loggers and module state `initialize_logging` changes."""
    monkeypatch.setattr(_logging_config, '_state', {'level': 'INFO', 'handler': None, 'patched': False})
    configure_logging = Mock()
    monkeypatch.setattr(scrapy_logging, 'configure_logging', configure_logging)

    loggers = [logging.getLogger(name) for name in _CONFIGURED_LOGGERS]
    saved = [(logger, list(logger.handlers), logger.level, logger.propagate) for logger in loggers]
    try:
        yield configure_logging
    finally:
        for logger, handlers, level, propagate in saved:
            logger.handlers[:] = handlers
            logger.setLevel(level)
            logger.propagate = propagate


def _use_log_level(monkeypatch: pytest.MonkeyPatch, level: str) -> None:
    monkeypatch.setattr(_logging_config, 'get_project_settings', lambda: Settings({'LOG_LEVEL': level}))


def _assert_configured(level: int) -> logging.Handler:
    """Assert every configured logger has one shared Apify handler and the given level, and return the handler."""
    handler = logging.getLogger().handlers[0]
    assert isinstance(handler.formatter, ActorLogFormatter)

    for name in _CONFIGURED_LOGGERS:
        logger = logging.getLogger(name)
        assert logger.handlers == [handler], name
        assert logger.level == level, name
        assert logger.propagate is False, name

    return handler


@pytest.mark.usefixtures('scrapy_configure_logging')
def test_initialize_logging_configures_loggers_from_project_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """The root, Apify, Scrapy and supplemental loggers get the Apify formatter and the `LOG_LEVEL` setting."""
    _use_log_level(monkeypatch, 'WARNING')

    initialize_logging()

    _assert_configured(logging.WARNING)


def test_scrapy_configure_logging_keeps_the_apify_configuration(
    monkeypatch: pytest.MonkeyPatch,
    scrapy_configure_logging: Mock,
) -> None:
    """When Scrapy reconfigures logging later, its own setup runs and the Apify handler and level are put back."""
    _use_log_level(monkeypatch, 'ERROR')
    initialize_logging()
    handler = _assert_configured(logging.ERROR)

    def scrapy_resets_logging(*_args: object, **_kwargs: object) -> None:
        scrapy_logger = logging.getLogger('scrapy')
        scrapy_logger.handlers[:] = [logging.NullHandler()]
        scrapy_logger.setLevel(logging.DEBUG)

    scrapy_configure_logging.side_effect = scrapy_resets_logging
    settings = Settings()

    scrapy_logging.configure_logging(settings, install_root_handler=False)

    scrapy_configure_logging.assert_called_once_with(settings, install_root_handler=False)
    assert _assert_configured(logging.ERROR) is handler


def test_initialize_logging_twice_wraps_scrapy_once_with_latest_settings(
    monkeypatch: pytest.MonkeyPatch,
    scrapy_configure_logging: Mock,
) -> None:
    """A second call does not wrap Scrapy's `configure_logging` again, and the wrapper applies the newest level."""
    _use_log_level(monkeypatch, 'INFO')
    initialize_logging()
    wrapper = scrapy_logging.configure_logging

    _use_log_level(monkeypatch, 'CRITICAL')
    initialize_logging()
    assert scrapy_logging.configure_logging is wrapper

    logging.getLogger('apify').setLevel(logging.DEBUG)
    scrapy_logging.configure_logging()

    scrapy_configure_logging.assert_called_once_with()
    _assert_configured(logging.CRITICAL)
