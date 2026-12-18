from __future__ import annotations

import asyncio
import gzip
import io
import json
import logging
import pickle
from datetime import timedelta
from time import time
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, Mock

import pytest
from scrapy import Request, Spider
from scrapy.http import HtmlResponse
from scrapy.settings import Settings
from scrapy.utils.test import get_crawler

from apify.scrapy._async_thread import AsyncThread
from apify.scrapy.extensions._httpcache import ApifyCacheStorage, from_gzip, get_kvs_name, read_gzip_time, to_gzip
from apify.storage_clients import ApifyStorageClient
from apify.storages import KeyValueStore

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Coroutine, Iterator

FIXTURE_DICT = {'name': 'Alice'}

# Gzip-compressed JSON (the pickle-free format) of FIXTURE_DICT with mtime=0.
FIXTURE_BYTES = (
    b'\x1f\x8b\x08\x00\x00\x00\x00\x00\x02\xff\xabV\xcaK\xccMU\xb2RPr\xcc\xc9LNU'
    b'\xaa\x05\x00\x03\x9a\x9d\xb0\x11\x00\x00\x00'
)


def test_gzip() -> None:
    """`to_gzip` then `from_gzip` round-trips a dict unchanged."""
    assert from_gzip(to_gzip(FIXTURE_DICT)) == FIXTURE_DICT


def test_to_gzip() -> None:
    """`to_gzip` produces gzip-compressed JSON with the given mtime in its header."""
    data_bytes = to_gzip(FIXTURE_DICT, mtime=0)

    # The header's extra-flags byte and the deflate stream differ across CPython and zlib versions, so
    # compare the decompressed payload and the mtime.
    assert gzip.decompress(data_bytes) == gzip.decompress(FIXTURE_BYTES)
    assert read_gzip_time(data_bytes) == 0


def test_from_gzip() -> None:
    """`from_gzip` decodes gzip-compressed JSON bytes back into the original dict."""
    data_dict = from_gzip(FIXTURE_BYTES)

    assert data_dict == FIXTURE_DICT


def test_read_gzip_time() -> None:
    """`read_gzip_time` reads the mtime stored in the gzip header (here 0)."""
    assert read_gzip_time(FIXTURE_BYTES) == 0


def test_read_gzip_time_non_zero() -> None:
    """`read_gzip_time` reads back a non-zero mtime written into the gzip header."""
    current_time = int(time())
    data_bytes = to_gzip(FIXTURE_DICT, mtime=current_time)

    assert read_gzip_time(data_bytes) == current_time


def test_gzip_round_trips_binary_response() -> None:
    """A cached response with a binary body and Scrapy-style bytes headers round-trips."""
    data = {
        'status': 200,
        'url': 'https://example.com',
        'headers': {b'Content-Type': [b'text/html'], b'X-Bin': [b'\x00\xff']},
        'body': b'<html>\xff\xfe</html>',
    }

    assert from_gzip(to_gzip(data)) == data


def test_from_gzip_rejects_pickle_payload() -> None:
    """Cache entries are gzip-compressed JSON, so a pickle payload is rejected rather than loaded."""
    with io.BytesIO() as byte_stream:
        with gzip.GzipFile(fileobj=byte_stream, mode='wb') as gzip_file:
            pickle.dump({'status': 200, 'body': b'x'}, gzip_file, protocol=4)
        pickle_payload = byte_stream.getvalue()

    with pytest.raises((UnicodeDecodeError, json.JSONDecodeError, ValueError)):
        from_gzip(pickle_payload)


class _FakeAsyncThread:
    def run_coro(self, coro: Any, *_: Any, **__: Any) -> Any:
        loop = asyncio.new_event_loop()
        try:
            return loop.run_until_complete(coro)
        finally:
            loop.close()

    def close(self) -> None:
        """No-op; `close_spider` calls this when shutting the cache storage down."""


class _FakeKvs:
    def __init__(self, value: bytes | None) -> None:
        self._value = value

    async def get_value(self, _: str) -> bytes | None:
        return self._value

    async def set_value(self, _: str, value: bytes) -> None:
        self._value = value


class _FakeFingerprinter:
    def fingerprint(self, _: Request) -> bytes:
        return b'\xab\xcd'


def _make_storage(value: bytes | None, *, expiration_secs: int = 0) -> ApifyCacheStorage:
    storage = ApifyCacheStorage(Settings({'HTTPCACHE_EXPIRATION_SECS': expiration_secs}))
    storage._async_thread = _FakeAsyncThread()  # ty: ignore[invalid-assignment]
    storage._kvs = _FakeKvs(value)  # ty: ignore[invalid-assignment]
    storage._fingerprinter = _FakeFingerprinter()  # ty: ignore[invalid-assignment]
    return storage


def test_retrieve_response_returns_cached_response() -> None:
    """A stored gzip-JSON entry is returned as a reconstructed Scrapy response."""
    data = {'status': 200, 'url': 'https://example.com', 'headers': {}, 'body': b'hello'}
    storage = _make_storage(to_gzip(data))
    response = storage.retrieve_response(None, Request('https://example.com'))  # ty: ignore[invalid-argument-type]
    assert response is not None
    assert response.status == 200
    assert response.body == b'hello'


def test_retrieve_response_ignores_legacy_pickle_item() -> None:
    """A legacy gzip-pickle entry degrades to a cache miss instead of raising."""
    # A gzip-wrapped pickle payload is the legacy (pre-JSON) cache format that the JSON reader cannot
    # load. After the upgrade, such an item must degrade to a cache miss instead of raising and breaking
    # the download, so the cache self-heals (re-fetch and re-store as JSON) rather than crashing.
    with io.BytesIO() as byte_stream:
        with gzip.GzipFile(fileobj=byte_stream, mode='wb') as gzip_file:
            pickle.dump({'status': 200, 'body': b'x'}, gzip_file, protocol=4)
        legacy_pickle = byte_stream.getvalue()
    storage = _make_storage(legacy_pickle)
    assert storage.retrieve_response(None, Request('https://example.com')) is None  # ty: ignore[invalid-argument-type]


def test_retrieve_response_missing_key_is_cache_miss() -> None:
    """A valid payload missing an expected field (here `url`) degrades to a cache miss, not a `KeyError`."""
    value = to_gzip({'status': 200, 'headers': {}, 'body': b'x'})  # no 'url'
    storage = _make_storage(value)
    assert storage.retrieve_response(None, Request('https://example.com')) is None  # ty: ignore[invalid-argument-type]


def test_store_then_retrieve_round_trips_response() -> None:
    """A stored response round-trips through the cache and is persisted as gzip-JSON, never pickle."""
    storage = _make_storage(None)
    request = Request('https://example.com')
    response = HtmlResponse(
        url='https://example.com',
        status=200,
        headers={'Content-Type': 'text/html'},
        body=b'<html>cached</html>',
    )

    storage.store_response(None, request, response)  # ty: ignore[invalid-argument-type]

    # The persisted bytes are gzip-compressed JSON (decodable by `from_gzip`), never a pickle payload.
    stored = cast('_FakeKvs', storage._kvs)._value
    assert isinstance(stored, bytes)
    assert from_gzip(stored)['body'] == b'<html>cached</html>'

    retrieved = storage.retrieve_response(None, request)  # ty: ignore[invalid-argument-type]
    assert retrieved is not None
    assert retrieved.status == 200
    assert retrieved.url == 'https://example.com'
    assert retrieved.body == b'<html>cached</html>'
    assert retrieved.headers.get('Content-Type') == b'text/html'


def test_retrieve_response_treats_expired_entry_as_miss() -> None:
    """A cached entry older than `HTTPCACHE_EXPIRATION_SECS` is a cache miss at retrieval time."""
    data = {'status': 200, 'url': 'https://example.com', 'headers': {}, 'body': b'x'}
    storage = _make_storage(to_gzip(data, mtime=0), expiration_secs=100)
    request = Request('https://example.com')
    # Retrieved 1000s after the entry's mtime (0), well past the 100s expiration window.
    assert storage.retrieve_response(None, request, current_time=1000) is None  # ty: ignore[invalid-argument-type]


def test_retrieve_response_returns_fresh_entry_within_expiration() -> None:
    """An entry newer than `HTTPCACHE_EXPIRATION_SECS` is still a cache hit at retrieval time."""
    data = {'status': 200, 'url': 'https://example.com', 'headers': {}, 'body': b'hello'}
    storage = _make_storage(to_gzip(data, mtime=950), expiration_secs=100)
    request = Request('https://example.com')
    response = storage.retrieve_response(None, request, current_time=1000)  # ty: ignore[invalid-argument-type]
    assert response is not None
    assert response.body == b'hello'


class _KeyIterator:
    """A plain async iterator over a snapshot of keys (not a generator, so an early `break` needs no close)."""

    def __init__(self, keys: list[str]) -> None:
        self._keys = keys
        self._index = 0

    def __aiter__(self) -> _KeyIterator:
        return self

    async def __anext__(self) -> Any:
        if self._index >= len(self._keys):
            raise StopAsyncIteration
        key = self._keys[self._index]
        self._index += 1
        return SimpleNamespace(key=key)


class _RecordingKvs:
    """An in-memory key-value store double for the cleanup sweep that records deletions."""

    def __init__(self, items: dict[str, bytes | None]) -> None:
        self._items = dict(items)
        self.deleted: list[str] = []

    def iterate_keys(self) -> AsyncIterator[Any]:
        # Snapshot the keys, mirroring the real clients (so deleting while iterating is safe).
        return _KeyIterator(list(self._items))

    async def get_value(self, key: str) -> bytes | None:
        return self._items.get(key)

    async def delete_value(self, key: str) -> None:
        self.deleted.append(key)
        self._items.pop(key, None)


def _make_cleanup_storage(
    items: dict[str, bytes | None],
    *,
    expiration_secs: int,
    max_items: int = 100,
) -> tuple[ApifyCacheStorage, _RecordingKvs]:
    storage = ApifyCacheStorage(
        Settings({'HTTPCACHE_EXPIRATION_SECS': expiration_secs, 'APIFY_HTTPCACHE_EXPIRATION_MAX_ITEMS': max_items})
    )
    storage._async_thread = _FakeAsyncThread()  # ty: ignore[invalid-assignment]
    kvs = _RecordingKvs(items)
    storage._kvs = kvs  # ty: ignore[invalid-assignment]
    return storage, kvs


def test_close_spider_deletes_expired_and_malformed_but_keeps_valid() -> None:
    """The close-spider cleanup deletes expired and unreadable entries and leaves fresh ones in place."""
    current_time = 1000
    fresh = {'status': 200, 'url': 'https://example.com', 'headers': {}, 'body': b''}
    items: dict[str, bytes | None] = {
        'expired': to_gzip(fresh, mtime=0),  # age 1000s > expiration 100s
        'valid': to_gzip(fresh, mtime=current_time),  # age 0s
        'malformed': b'bad',  # too short for read_gzip_time to parse the mtime header
    }
    storage, kvs = _make_cleanup_storage(items, expiration_secs=100)

    storage.close_spider(None, current_time=current_time)  # ty: ignore[invalid-argument-type]

    assert set(kvs.deleted) == {'expired', 'malformed'}


def test_close_spider_respects_max_items() -> None:
    """At most `APIFY_HTTPCACHE_EXPIRATION_MAX_ITEMS` entries are swept per close (exactly max, not max+1)."""
    current_time = 1000
    expired = to_gzip({'status': 200, 'url': 'https://example.com', 'headers': {}, 'body': b''}, mtime=0)
    items: dict[str, bytes | None] = {f'k{i}': expired for i in range(5)}
    storage, kvs = _make_cleanup_storage(items, expiration_secs=100, max_items=2)

    storage.close_spider(None, current_time=current_time)  # ty: ignore[invalid-argument-type]

    assert len(kvs.deleted) == 2


def test_close_spider_closes_thread_even_when_cleanup_fails(caplog: pytest.LogCaptureFixture) -> None:
    """A best-effort cleanup failure is logged and swallowed; the async thread is still closed, not leaked."""
    closed: list[bool] = []

    class _FailingAsyncThread:
        def run_coro(self, coro: Any, *_: Any, **__: Any) -> Any:
            coro.close()  # we never run it; just avoid an un-awaited coroutine warning
            raise RuntimeError('cleanup boom')

        def close(self, *_: Any, **__: Any) -> None:
            closed.append(True)

    storage = ApifyCacheStorage(Settings({'HTTPCACHE_EXPIRATION_SECS': 100}))
    storage._async_thread = _FailingAsyncThread()  # ty: ignore[invalid-assignment]
    storage._kvs = _FakeKvs(None)  # ty: ignore[invalid-assignment]

    with caplog.at_level(logging.ERROR, logger='apify.scrapy.extensions._httpcache'):
        storage.close_spider(None, current_time=1000)  # ty: ignore[invalid-argument-type]

    assert closed == [True]
    assert 'Failed to clean up expired cache items' in caplog.text


def test_cache_storage_reads_async_thread_timeout_setting() -> None:
    """`APIFY_ASYNC_THREAD_TIMEOUT_SECS` is read into the storage's async-thread timeout."""
    storage = ApifyCacheStorage(Settings({'APIFY_ASYNC_THREAD_TIMEOUT_SECS': 77}))
    assert storage._async_thread_timeout == timedelta(seconds=77)


def test_open_spider_passes_timeout_to_async_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    """`open_spider` constructs the async thread with the configured timeout."""
    captured: dict[str, Any] = {}

    class _RecordingAsyncThread:
        def __init__(self, default_timeout: timedelta | None = None) -> None:
            captured['default_timeout'] = default_timeout

        def run_coro(self, coro: Any, *_: Any, **__: Any) -> Any:
            coro.close()  # we never run it; just avoid an un-awaited coroutine warning
            return _FakeKvs(None)

    monkeypatch.setattr('apify.scrapy.extensions._httpcache.AsyncThread', _RecordingAsyncThread)

    storage = ApifyCacheStorage(Settings({'APIFY_ASYNC_THREAD_TIMEOUT_SECS': 77}))
    spider = SimpleNamespace(name='myspider', crawler=SimpleNamespace(request_fingerprinter=_FakeFingerprinter()))
    storage.open_spider(cast('Any', spider))

    assert captured['default_timeout'] == timedelta(seconds=77)


def test_open_spider_closes_async_thread_when_open_kvs_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """If opening the key-value store fails, `open_spider` closes the async thread rather than leaking it."""
    closed: list[bool] = []

    class _FailingAsyncThread:
        def __init__(self, default_timeout: timedelta | None = None) -> None:
            pass

        def run_coro(self, coro: Any, *_: Any, **__: Any) -> Any:
            coro.close()  # we never run it; just avoid an un-awaited coroutine warning
            raise RuntimeError('open boom')

        def close(self, *_: Any, **__: Any) -> None:
            closed.append(True)

    monkeypatch.setattr('apify.scrapy.extensions._httpcache.AsyncThread', _FailingAsyncThread)

    storage = ApifyCacheStorage(Settings())
    spider = SimpleNamespace(name='myspider', crawler=SimpleNamespace(request_fingerprinter=_FakeFingerprinter()))

    with pytest.raises(RuntimeError, match='open boom'):
        storage.open_spider(cast('Any', spider))

    assert closed == [True]


@pytest.mark.parametrize(
    ('spider_name', 'expected'),
    [
        pytest.param('test', 'httpcache-test', id='simple'),
        pytest.param('123', 'httpcache-123', id='digits'),
        pytest.param('test-spider', 'httpcache-test-spider', id='hyphen'),
        pytest.param('test_spider', 'httpcache-test-spider', id='underscore'),
        pytest.param('test spider', 'httpcache-test-spider', id='space'),
        pytest.param('test👻spider', 'httpcache-test-spider', id='emoji'),
        pytest.param('test@spider', 'httpcache-test-spider', id='special-char'),
        pytest.param('   test   spider   ', 'httpcache-test-spider', id='extra-whitespace'),
        pytest.param('testspider.com', 'httpcache-testspider-com', id='dot'),
        pytest.param('t' * 100, 'httpcache-tttttttttttttttttttttttttttttttttttttttttttttttttt', id='too-long'),
    ],
)
def test_get_kvs_name(spider_name: str, expected: str) -> None:
    """A spider name is normalized into a valid `httpcache-<slug>` key-value store name."""
    assert get_kvs_name(spider_name) == expected


@pytest.mark.parametrize(
    ('spider_name'),
    [
        pytest.param('', id='empty'),
        pytest.param('-', id='hyphen-only'),
        pytest.param('-@-/-', id='special-chars-only'),
    ],
)
def test_get_kvs_name_raises(spider_name: str) -> None:
    """A spider name that normalizes to empty raises `ValueError`."""
    with pytest.raises(ValueError, match=r'Unsupported spider name'):
        assert get_kvs_name(spider_name)


class DummySpider(Spider):
    name = 'dummy_spider'


def _make_spider(settings: dict[str, Any] | None = None) -> DummySpider:
    """Create a spider bound to a real crawler, which provides Scrapy's request fingerprinter."""
    crawler = get_crawler(DummySpider, settings_dict=settings)
    return DummySpider.from_crawler(crawler)


def _failing_run_coro(error: BaseException) -> Callable[..., Any]:
    """Build a `run_coro` side effect that closes the coroutine it is given and raises `error`."""

    def run_coro(coro: Coroutine, *_args: Any, **_kwargs: Any) -> Any:
        coro.close()
        raise error

    return run_coro


@pytest.fixture
def opened_storage() -> Iterator[tuple[ApifyCacheStorage, DummySpider]]:
    """An `ApifyCacheStorage` opened on a local key-value store, on a real background event loop thread."""
    spider = _make_spider()
    storage = ApifyCacheStorage(spider.settings)
    storage.open_spider(spider)
    try:
        yield storage, spider
    finally:
        storage.close_spider(spider)


def test_cache_storage_round_trips_response_through_local_key_value_store(
    opened_storage: tuple[ApifyCacheStorage, DummySpider],
) -> None:
    """Outside the platform the cache opens a local key-value store, misses first and returns a stored response."""
    storage, spider = opened_storage
    request = Request('https://example.com/page')
    response = HtmlResponse(url=request.url, status=200, headers={'Content-Type': 'text/html'}, body=b'<p>hi</p>')

    assert storage.retrieve_response(spider, request) is None

    storage.store_response(spider, request, response)
    cached = storage.retrieve_response(spider, request)

    assert cached is not None
    assert cached.url == request.url
    assert cached.body == b'<p>hi</p>'


def test_close_spider_without_expiration_skips_cleanup_and_closes_thread() -> None:
    """With expiration disabled, closing the spider deletes nothing and still shuts down the event loop thread."""
    async_thread = Mock(spec=AsyncThread)
    storage = ApifyCacheStorage(Settings({'HTTPCACHE_EXPIRATION_SECS': 0}))
    storage._async_thread = async_thread

    storage.close_spider(_make_spider())

    async_thread.run_coro.assert_not_called()
    async_thread.close.assert_called_once_with()


def test_open_spider_on_platform_uses_apify_storage_client(monkeypatch: pytest.MonkeyPatch) -> None:
    """On the platform the cache key-value store is opened by name through `ApifyStorageClient`."""
    monkeypatch.setenv('APIFY_IS_AT_HOME', '1')
    open_kvs = AsyncMock(return_value=Mock(spec=KeyValueStore))
    monkeypatch.setattr(KeyValueStore, 'open', open_kvs)
    spider = _make_spider()
    storage = ApifyCacheStorage(spider.settings)

    storage.open_spider(spider)
    storage.close_spider(spider)

    open_kvs.assert_awaited_once()
    assert open_kvs.await_args is not None
    kwargs = open_kvs.await_args.kwargs
    assert kwargs['name'] == 'httpcache-dummy-spider'
    assert isinstance(kwargs['storage_client'], ApifyStorageClient)
    assert kwargs['configuration'].is_at_home is True


def test_open_spider_keeps_original_error_when_closing_thread_fails(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A failure to close the thread after a failed open is logged, and the open error is what propagates."""
    async_thread = Mock(spec=AsyncThread)
    async_thread.run_coro.side_effect = _failing_run_coro(RuntimeError('open boom'))
    async_thread.close.side_effect = RuntimeError('close boom')
    monkeypatch.setattr('apify.scrapy.extensions._httpcache.AsyncThread', Mock(return_value=async_thread))
    storage = ApifyCacheStorage(Settings())

    with caplog.at_level(logging.ERROR), pytest.raises(RuntimeError, match='open boom'):
        storage.open_spider(_make_spider())

    assert 'Failed to open the cache key-value store.' in caplog.messages
    assert 'Failed to close the async thread after a failed cache storage open.' in caplog.messages


@pytest.mark.parametrize(
    'call',
    [
        pytest.param(lambda storage, spider: storage.close_spider(spider), id='close-spider'),
        pytest.param(
            lambda storage, spider: storage.retrieve_response(spider, Request('https://example.com')),
            id='retrieve-response',
        ),
        pytest.param(
            lambda storage, spider: storage.store_response(
                spider, Request('https://example.com'), HtmlResponse(url='https://example.com')
            ),
            id='store-response',
        ),
    ],
)
def test_cache_storage_methods_require_open_spider(call: Callable[[ApifyCacheStorage, Spider], Any]) -> None:
    """Using the cache storage before `open_spider` raises `ValueError`."""
    storage = ApifyCacheStorage(Settings())

    with pytest.raises(ValueError, match='Async thread not initialized'):
        call(storage, _make_spider())


@pytest.mark.parametrize(
    ('close_error', 'level', 'message'),
    [
        pytest.param(
            KeyboardInterrupt(), logging.WARNING, 'Shutdown interrupted by KeyboardInterrupt!', id='keyboard-interrupt'
        ),
        pytest.param(
            RuntimeError('boom'), logging.ERROR, 'Exception occurred while shutting down cache storage', id='error'
        ),
    ],
)
def test_close_spider_logs_thread_shutdown_failure(
    caplog: pytest.LogCaptureFixture,
    close_error: BaseException,
    level: int,
    message: str,
) -> None:
    """A failure while shutting down the event loop thread is logged and does not escape `close_spider`."""
    async_thread = Mock(spec=AsyncThread)
    async_thread.close.side_effect = close_error
    storage = ApifyCacheStorage(Settings())
    storage._async_thread = async_thread

    with caplog.at_level(logging.DEBUG, logger='apify.scrapy.extensions._httpcache'):
        storage.close_spider(_make_spider())

    assert (level, message) in [(record.levelno, record.getMessage()) for record in caplog.records]


def test_retrieve_response_logs_and_raises_storage_error(
    opened_storage: tuple[ApifyCacheStorage, DummySpider],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A key-value store failure during retrieval is logged with its traceback and re-raised."""
    storage, spider = opened_storage
    monkeypatch.setattr(KeyValueStore, 'get_value', AsyncMock(side_effect=RuntimeError('read boom')))

    with caplog.at_level(logging.ERROR), pytest.raises(RuntimeError, match='read boom'):
        storage.retrieve_response(spider, Request('https://example.com'))

    (record,) = [record for record in caplog.records if record.levelno == logging.ERROR]
    assert record.getMessage() == 'Failed to retrieve a response from the cache.'
    assert record.exc_info is not None


def test_store_response_logs_and_raises_storage_error(
    opened_storage: tuple[ApifyCacheStorage, DummySpider],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A key-value store failure while storing a response is logged with its traceback and re-raised."""
    storage, spider = opened_storage
    monkeypatch.setattr(KeyValueStore, 'set_value', AsyncMock(side_effect=RuntimeError('write boom')))

    with caplog.at_level(logging.ERROR), pytest.raises(RuntimeError, match='write boom'):
        storage.store_response(spider, Request('https://example.com'), HtmlResponse(url='https://example.com'))

    (record,) = [record for record in caplog.records if record.levelno == logging.ERROR]
    assert record.getMessage() == 'Failed to store a response in the cache.'
    assert record.exc_info is not None


def test_from_gzip_rejects_non_dict_payload() -> None:
    """A cached payload that decodes to something other than a dict raises `TypeError`."""
    payload = gzip.compress(json.dumps(['not', 'a', 'dict']).encode())

    with pytest.raises(TypeError, match='Expected a dict'):
        from_gzip(payload)
