from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from itertools import chain, repeat
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Literal
from unittest.mock import AsyncMock, Mock

import pytest

from apify_client._models import (
    AddedRequest,
    BatchAddResult,
    LockedRequestQueueHead,
    LockedRequestQueueHeadItem,
    RequestLockInfo,
    RequestQueueHead,
    RequestQueueHeadItem,
    RequestQueueResource,
    RequestQueueStats,
    RequestRegistration,
    UnprocessedRequest,
)
from apify_client._models import RequestResource as ClientRequest
from crawlee.storage_clients.models import AddRequestsResponse, ProcessedRequest, RequestQueueMetadata
from tests.unit.storage_clients._fake_api import (
    api_configuration,
    collection_path,
    not_found_payload,
    storage_path,
    storage_payload,
)

from apify import Request
from apify.storage_clients._apify._models import ApifyRequestQueueMetadata
from apify.storage_clients._apify._request_queue_client import ApifyRequestQueueClient
from apify.storage_clients._apify._request_queue_shared_client import ApifyRequestQueueSharedClient
from apify.storage_clients._apify._request_queue_single_client import ApifyRequestQueueSingleClient
from apify.storage_clients._apify._utils import unique_key_to_request_id

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from pytest_httpserver import HTTPServer


def _make_metadata() -> RequestQueueMetadata:
    now = datetime.now(tz=UTC)
    return RequestQueueMetadata(
        id='test-rq-id',
        name='test-rq',
        accessed_at=now,
        created_at=now,
        modified_at=now,
        had_multiple_clients=False,
        handled_request_count=0,
        pending_request_count=0,
        total_request_count=0,
    )


def _batch_result(
    *,
    processed: Sequence[Request] = (),
    unprocessed: Sequence[Request] = (),
    already_handled: Sequence[Request] = (),
) -> BatchAddResult:
    """Build a `batch_add_requests` response with explicit processed / unprocessed / already handled splits."""
    return BatchAddResult.model_construct(
        processed_requests=[
            AddedRequest.model_construct(
                request_id=unique_key_to_request_id(request.unique_key),
                unique_key=request.unique_key,
                was_already_present=False,
                was_already_handled=False,
            )
            for request in processed
        ]
        + [
            AddedRequest.model_construct(
                request_id=unique_key_to_request_id(request.unique_key),
                unique_key=request.unique_key,
                was_already_present=True,
                was_already_handled=True,
            )
            for request in already_handled
        ],
        unprocessed_requests=[
            UnprocessedRequest.model_construct(
                unique_key=request.unique_key,
                url=request.url,
                method=request.method,
            )
            for request in unprocessed
        ],
    )


def _batch_result_all_processed(requests: Sequence[Request]) -> BatchAddResult:
    """Build a `batch_add_requests` response marking every request as newly processed."""
    return _batch_result(processed=requests)


def _make_single_client(
    api_client: AsyncMock | None = None,
) -> tuple[ApifyRequestQueueSingleClient, AsyncMock]:
    if api_client is None:
        api_client = AsyncMock()
    client = ApifyRequestQueueSingleClient(api_client=api_client, metadata=_make_metadata(), cache_size=100)
    return client, api_client


def _make_shared_client(
    api_client: AsyncMock | None = None,
) -> tuple[ApifyRequestQueueSharedClient, AsyncMock]:
    if api_client is None:
        api_client = AsyncMock()
    metadata = _make_metadata()
    client = ApifyRequestQueueSharedClient(
        api_client=api_client,
        metadata=metadata,
        cache_size=100,
        metadata_getter=AsyncMock(return_value=metadata),
    )
    return client, api_client


def _empty_locked_head(*, queue_has_locked_requests: bool = False) -> LockedRequestQueueHead:
    """Build an empty `list_and_lock_head` response, optionally reporting locked requests."""
    return LockedRequestQueueHead(
        limit=1,
        queue_modified_at=datetime.now(tz=UTC),
        queue_has_locked_requests=queue_has_locked_requests,
        had_multiple_clients=True,
        lock_secs=60,
        items=[],
    )


def _client_request(request: Request, *, handled_at: datetime | None) -> ClientRequest:
    """Build a `get_request` response for the given request in the given handled state."""
    return ClientRequest.model_validate(
        request.model_dump(by_alias=True)
        | {'id': unique_key_to_request_id(request.unique_key), 'handledAt': handled_at}
    )


def _request_registration(request: Request, *, was_already_handled: bool) -> RequestRegistration:
    """Build an `update_request` response reporting the given pre-update handled state."""
    return RequestRegistration(
        request_id=unique_key_to_request_id(request.unique_key),
        was_already_present=True,
        was_already_handled=was_already_handled,
    )


def test_unique_key_to_request_id_length() -> None:
    unique_key = 'exampleKey123'
    request_id = unique_key_to_request_id(unique_key, request_id_length=15)
    assert len(request_id) == 15, 'Request ID should have the correct length.'


def test_unique_key_to_request_id_consistency() -> None:
    unique_key = 'consistentKey'
    request_id_1 = unique_key_to_request_id(unique_key)
    request_id_2 = unique_key_to_request_id(unique_key)
    assert request_id_1 == request_id_2, 'The same unique key should generate consistent request IDs.'


@pytest.mark.parametrize(
    ('stats', 'expected_read_count'),
    [
        pytest.param(None, None, id='none-coerced-to-default'),
        pytest.param({'readCount': 5}, 5, id='populated-passed-through'),
    ],
)
def test_metadata_stats_validation(stats: dict | None, expected_read_count: int | None) -> None:
    """A `stats: None` payload (as `open()` produces via `model_dump`) defaults; a populated one passes through."""
    now = datetime.now(tz=UTC)
    metadata = ApifyRequestQueueMetadata.model_validate(
        {
            'id': 'test-rq-id',
            'name': None,
            'accessedAt': now,
            'createdAt': now,
            'modifiedAt': now,
            'hadMultipleClients': False,
            'handledRequestCount': 0,
            'pendingRequestCount': 0,
            'totalRequestCount': 0,
            'stats': stats,
        }
    )
    assert isinstance(metadata.stats, RequestQueueStats)
    assert metadata.stats.read_count == expected_read_count


@pytest.mark.parametrize(
    ('unique_key', 'expected_request_id'),
    [
        pytest.param('abc', 'ungWv48BzpBQUDe', id='basic-abc'),
        pytest.param('uniqueKey', 'xiWPs083cree7mH', id='keyword-unique-key'),
        pytest.param('', '47DEQpj8HBSaTIm', id='empty-string'),
        pytest.param('测试中文', 'lKPdJkdvw8MXEUp', id='non-ascii-characters'),
        pytest.param('test+/=', 'XZRQjhoG0yjfnYD', id='url-unsafe-characters'),
    ],
)
def test_unique_key_to_request_id_matches_known_values(unique_key: str, expected_request_id: str) -> None:
    request_id = unique_key_to_request_id(unique_key)
    assert request_id == expected_request_id, f'Unique key "{unique_key}" should produce the expected request ID.'


@pytest.mark.parametrize(
    ('in_progress_count', 'expected_limit'),
    [
        pytest.param(0, 200, id='no-in-progress'),
        pytest.param(300, 500, id='pads-by-in-progress'),
        pytest.param(900, ApifyRequestQueueSingleClient._MAX_HEAD_ITEMS, id='caps-at-max-head-items'),
    ],
)
async def test_list_head_limit(in_progress_count: int, expected_limit: int) -> None:
    client, api_client = _make_single_client()
    api_client.list_head = AsyncMock(
        return_value=RequestQueueHead(
            limit=expected_limit,
            queue_modified_at=datetime.now(tz=UTC),
            had_multiple_clients=False,
            items=[],
        )
    )
    client._requests_in_progress = {f'req_{i}' for i in range(in_progress_count)}

    await client._list_head()

    api_client.list_head.assert_awaited_once_with(limit=expected_limit)


# Adding a request through `batch_add_requests` must never poison the local dedup cache or report false
# success. A failed add leaves nothing cached, so a later add (sequential or concurrent) still reaches the
# platform; a concurrent producer of the same request deduplicates against the in-flight add instead of
# re-sending it, yet is only told the request is present once the platform actually accepts it.


@pytest.mark.parametrize('access', [pytest.param('single', id='single'), pytest.param('shared', id='shared')])
async def test_failed_batch_add_does_not_poison_dedup_cache(access: str) -> None:
    """A failed `batch_add_requests` leaves no cached entry, so a retry still reaches the platform."""
    client, api_client = _make_single_client() if access == 'single' else _make_shared_client()
    # The single client lazily initializes its caches via `list_requests`; harmless for the shared client.
    api_client.list_requests = AsyncMock(return_value=SimpleNamespace(items=[]))
    request = Request.from_url('https://example.com/1')
    request_id = unique_key_to_request_id(request.unique_key)

    # First attempt: the platform call fails.
    api_client.batch_add_requests = AsyncMock(side_effect=RuntimeError('network down'))
    with pytest.raises(RuntimeError):
        await client.add_batch_of_requests([request])
    assert request_id not in client._requests_cache

    # Retry: the platform call succeeds. The request must be sent again, not deduped away.
    api_client.batch_add_requests = AsyncMock(return_value=_batch_result_all_processed([request]))
    await client.add_batch_of_requests([request])

    api_client.batch_add_requests.assert_awaited_once()
    assert api_client.batch_add_requests.await_args is not None
    assert len(api_client.batch_add_requests.await_args.kwargs['requests']) == 1


async def _start_first_then_concurrent_producer(
    client: ApifyRequestQueueSingleClient | ApifyRequestQueueSharedClient,
    request: Request,
    *,
    in_flight: asyncio.Event,
) -> tuple[asyncio.Task[AddRequestsResponse], asyncio.Task[AddRequestsResponse]]:
    """Start one producer, wait until its `batch_add_requests` is in flight, then start a concurrent producer
    of the same request and let it park on the in-flight add. Returns the (first, second) tasks."""
    if isinstance(client, ApifyRequestQueueSingleClient):
        # Skip the lazy `list_requests` init so the concurrent producer's only suspension point is the
        # in-flight future, which makes the scheduling below deterministic.
        client._initialized_caches = True

    first = asyncio.create_task(client.add_batch_of_requests([request]))
    await in_flight.wait()
    second = asyncio.create_task(client.add_batch_of_requests([request]))
    await asyncio.sleep(0)  # let the concurrent producer classify and park on the in-flight future
    return first, second


@pytest.mark.parametrize('access', [pytest.param('single', id='single'), pytest.param('shared', id='shared')])
async def test_concurrent_add_failure_does_not_falsely_dedupe(access: str) -> None:
    """While one producer's `batch_add_requests` is in flight and then fails, a concurrent producer of the same
    request must not report false success: the request is returned unprocessed (so the caller retries it)."""
    client, api_client = _make_single_client() if access == 'single' else _make_shared_client()
    request = Request.from_url('https://example.com/1')
    request_id = unique_key_to_request_id(request.unique_key)

    in_flight = asyncio.Event()
    release = asyncio.Event()
    call_count = 0

    async def batch_add(*, requests: list, forefront: bool = False) -> BatchAddResult:  # noqa: ARG001
        nonlocal call_count
        call_count += 1
        in_flight.set()
        await release.wait()
        raise RuntimeError('network down')

    api_client.batch_add_requests = AsyncMock(side_effect=batch_add)

    first, second = await _start_first_then_concurrent_producer(client, request, in_flight=in_flight)

    # Nothing is committed while the first call is still in flight, so the concurrent producer cannot observe a
    # false "already present" entry.
    assert request_id not in client._requests_cache

    # Let the first producer fail.
    release.set()
    with pytest.raises(RuntimeError):
        await first

    # The concurrent producer deduplicated against the in-flight add (no second API call), but because that add
    # failed it must be told the request is unprocessed rather than receiving false success.
    response = await second
    assert call_count == 1
    assert [unprocessed.unique_key for unprocessed in response.unprocessed_requests] == [request.unique_key]
    assert all(processed.unique_key != request.unique_key for processed in response.processed_requests)
    assert request_id not in client._requests_cache


@pytest.mark.parametrize('access', [pytest.param('single', id='single'), pytest.param('shared', id='shared')])
async def test_concurrent_add_deduplicates_against_in_flight(access: str) -> None:
    """A concurrent producer of an in-flight request deduplicates against it: only one `batch_add_requests` call
    is made, and once it succeeds the concurrent producer is told the request is already present."""
    client, api_client = _make_single_client() if access == 'single' else _make_shared_client()
    request = Request.from_url('https://example.com/1')
    request_id = unique_key_to_request_id(request.unique_key)

    in_flight = asyncio.Event()
    release = asyncio.Event()
    call_count = 0

    async def batch_add(*, requests: list, forefront: bool = False) -> BatchAddResult:  # noqa: ARG001
        nonlocal call_count
        call_count += 1
        in_flight.set()
        await release.wait()
        return _batch_result_all_processed([request])

    api_client.batch_add_requests = AsyncMock(side_effect=batch_add)

    first, second = await _start_first_then_concurrent_producer(client, request, in_flight=in_flight)

    # Let the first producer succeed.
    release.set()
    first_response = await first
    second_response = await second

    assert call_count == 1
    assert request_id in client._requests_cache
    # The first producer added the request, the concurrent one deduplicated against the in-flight add.
    assert [processed.unique_key for processed in first_response.processed_requests] == [request.unique_key]
    assert [processed.unique_key for processed in second_response.processed_requests] == [request.unique_key]
    assert second_response.processed_requests[0].was_already_present is True
    assert second_response.unprocessed_requests == []


@pytest.mark.parametrize('access', [pytest.param('single', id='single'), pytest.param('shared', id='shared')])
async def test_partial_unprocessed_commits_only_accepted_requests(access: str) -> None:
    """When the platform accepts only part of a batch, only the accepted requests are cached. The rejected one
    leaves no entry behind, so a later retry re-sends it while the accepted one is deduped locally."""
    client, api_client = _make_single_client() if access == 'single' else _make_shared_client()
    api_client.list_requests = AsyncMock(return_value=SimpleNamespace(items=[]))
    accepted = Request.from_url('https://example.com/accepted')
    rejected = Request.from_url('https://example.com/rejected')
    accepted_id = unique_key_to_request_id(accepted.unique_key)
    rejected_id = unique_key_to_request_id(rejected.unique_key)

    api_client.batch_add_requests = AsyncMock(return_value=_batch_result(processed=[accepted], unprocessed=[rejected]))
    response = await client.add_batch_of_requests([accepted, rejected])

    # Only the accepted request is committed to the local cache; the rejected one is not.
    assert accepted_id in client._requests_cache
    assert rejected_id not in client._requests_cache
    # The response mirrors the platform split, and no in-flight marker is left behind.
    assert [processed.unique_key for processed in response.processed_requests] == [accepted.unique_key]
    assert [unprocessed.unique_key for unprocessed in response.unprocessed_requests] == [rejected.unique_key]
    assert client._requests_being_added == {}

    # Retry both: the rejected request must reach the platform again (it was not poisoned), while the accepted one
    # is deduped locally and never re-sent.
    api_client.batch_add_requests = AsyncMock(return_value=_batch_result(processed=[rejected]))
    await client.add_batch_of_requests([accepted, rejected])

    api_client.batch_add_requests.assert_awaited_once()
    assert api_client.batch_add_requests.await_args is not None
    resent = api_client.batch_add_requests.await_args.kwargs['requests']
    assert [request.unique_key for request in resent] == [rejected.unique_key]


async def test_single_skips_request_batch_add_reported_already_handled() -> None:
    """A request the platform reports as already handled is not cached, and `fetch_next_request()` returns `None`."""
    client, api_client = _make_single_client()
    api_client.list_requests = AsyncMock(return_value=SimpleNamespace(items=[]))
    api_client.list_head = AsyncMock(
        return_value=RequestQueueHead(
            limit=1, queue_modified_at=datetime.now(tz=UTC), had_multiple_clients=False, items=[]
        )
    )
    request = Request.from_url('https://example.com/handled')
    request_id = unique_key_to_request_id(request.unique_key)
    api_client.batch_add_requests = AsyncMock(return_value=_batch_result(already_handled=[request]))

    await client.add_batch_of_requests([request])

    assert request_id not in client._requests_cache
    assert request_id in client._requests_already_handled
    assert await client.fetch_next_request() is None


async def test_shared_batch_add_reported_already_handled_needs_no_confirmation() -> None:
    """A request the platform reports as already handled is cached as handled; `is_finished()` does not re-fetch it."""
    client, api_client = _make_shared_client()
    request = Request.from_url('https://example.com/handled')
    request_id = unique_key_to_request_id(request.unique_key)
    api_client.batch_add_requests = AsyncMock(return_value=_batch_result(already_handled=[request]))

    await client.add_batch_of_requests([request])

    assert request_id not in client._unhandled_request_ids
    api_client.list_and_lock_head = AsyncMock(return_value=_empty_locked_head())
    api_client.get_request = AsyncMock()
    assert await client.is_finished() is True
    api_client.get_request.assert_not_awaited()


@pytest.mark.parametrize(
    'platform_request_visible',
    [
        pytest.param(True, id='still-pending'),
        pytest.param(False, id='not-yet-visible'),
    ],
)
async def test_shared_is_finished_false_while_known_request_unhandled(*, platform_request_visible: bool) -> None:
    """An empty, lock-free head listing does not report the queue finished while a known request is unhandled:
    the eventually consistent head can miss a just-added request, so its state is confirmed by fetching it."""
    client, api_client = _make_shared_client()
    request = Request.from_url('https://example.com/1')
    request_id = unique_key_to_request_id(request.unique_key)

    api_client.batch_add_requests = AsyncMock(return_value=_batch_result_all_processed([request]))
    await client.add_batch_of_requests([request])

    api_client.list_and_lock_head = AsyncMock(return_value=_empty_locked_head())
    api_client.get_request = AsyncMock(
        return_value=_client_request(request, handled_at=None) if platform_request_visible else None
    )

    assert await client.is_finished() is False
    api_client.get_request.assert_awaited_once_with(request_id)


async def test_shared_is_finished_true_once_known_requests_confirmed_handled() -> None:
    """The queue reports finished once every known request is confirmed handled, and the confirmation is cached
    so repeated `is_finished` calls do not re-fetch the request."""
    client, api_client = _make_shared_client()
    request = Request.from_url('https://example.com/1')

    api_client.batch_add_requests = AsyncMock(return_value=_batch_result_all_processed([request]))
    await client.add_batch_of_requests([request])

    api_client.list_and_lock_head = AsyncMock(return_value=_empty_locked_head())
    api_client.get_request = AsyncMock(return_value=_client_request(request, handled_at=datetime.now(tz=UTC)))

    assert await client.is_finished() is True
    assert await client.is_finished() is True
    assert api_client.get_request.await_count == 1


async def test_shared_is_finished_false_when_head_reports_locked_requests() -> None:
    """Locked requests reported by the head listing mean the queue is not finished, without any per-request reads."""
    client, api_client = _make_shared_client()
    api_client.list_and_lock_head = AsyncMock(return_value=_empty_locked_head(queue_has_locked_requests=True))
    api_client.get_request = AsyncMock()

    assert await client.is_finished() is False
    api_client.get_request.assert_not_awaited()


async def test_shared_is_finished_true_on_queue_with_no_known_requests() -> None:
    """An empty, lock-free queue with no locally known requests reports finished without per-request reads."""
    client, api_client = _make_shared_client()
    api_client.list_and_lock_head = AsyncMock(return_value=_empty_locked_head())
    api_client.get_request = AsyncMock()

    assert await client.is_finished() is True
    api_client.get_request.assert_not_awaited()


async def test_shared_is_finished_true_after_this_client_marked_request_handled() -> None:
    """A request this client marked handled is trusted from the cache, so `is_finished` needs no per-request read."""
    client, api_client = _make_shared_client()
    request = Request.from_url('https://example.com/1')

    api_client.batch_add_requests = AsyncMock(return_value=_batch_result_all_processed([request]))
    await client.add_batch_of_requests([request])

    # The platform reports the pre-update state, so a first-time handle comes back as not yet handled.
    api_client.update_request = AsyncMock(return_value=_request_registration(request, was_already_handled=False))
    assert await client.mark_request_as_handled(request) is not None

    api_client.list_and_lock_head = AsyncMock(return_value=_empty_locked_head())
    api_client.get_request = AsyncMock()

    assert await client.is_finished() is True
    api_client.get_request.assert_not_awaited()


async def test_shared_is_finished_false_after_failed_mark_request_as_handled() -> None:
    """A failed `mark_request_as_handled` leaves the request unconfirmed, so `is_finished` re-checks it."""
    client, api_client = _make_shared_client()
    request = Request.from_url('https://example.com/1')
    request_id = unique_key_to_request_id(request.unique_key)

    api_client.batch_add_requests = AsyncMock(return_value=_batch_result_all_processed([request]))
    await client.add_batch_of_requests([request])

    api_client.update_request = AsyncMock(side_effect=RuntimeError('network down'))
    assert await client.mark_request_as_handled(request) is None

    api_client.list_and_lock_head = AsyncMock(return_value=_empty_locked_head())
    api_client.get_request = AsyncMock(return_value=_client_request(request, handled_at=None))

    assert await client.is_finished() is False
    api_client.get_request.assert_awaited_once_with(request_id)


async def test_shared_is_finished_false_after_reclaiming_handled_request() -> None:
    """A reclaimed previously-handled request is pending again, so `is_finished` re-checks it via the platform."""
    client, api_client = _make_shared_client()
    request = Request.from_url('https://example.com/1')
    request_id = unique_key_to_request_id(request.unique_key)

    api_client.batch_add_requests = AsyncMock(return_value=_batch_result_all_processed([request]))
    await client.add_batch_of_requests([request])

    api_client.update_request = AsyncMock(return_value=_request_registration(request, was_already_handled=False))
    await client.mark_request_as_handled(request)

    # Reclaim the handled request: the platform reports the pre-update (handled) state.
    api_client.update_request = AsyncMock(return_value=_request_registration(request, was_already_handled=True))
    assert await client.reclaim_request(request) is not None

    api_client.list_and_lock_head = AsyncMock(return_value=_empty_locked_head())
    api_client.get_request = AsyncMock(return_value=_client_request(request, handled_at=None))

    assert await client.is_finished() is False
    api_client.get_request.assert_awaited_once_with(request_id)


async def test_shared_is_finished_false_while_add_batch_in_flight() -> None:
    """The queue does not report finished while an `add_batch_of_requests` call is still in flight."""
    client, api_client = _make_shared_client()
    request = Request.from_url('https://example.com/1')

    in_flight = asyncio.Event()
    release = asyncio.Event()

    async def batch_add(*, requests: list, forefront: bool = False) -> BatchAddResult:  # noqa: ARG001
        in_flight.set()
        await release.wait()
        return _batch_result_all_processed([request])

    api_client.batch_add_requests = AsyncMock(side_effect=batch_add)
    api_client.list_and_lock_head = AsyncMock(return_value=_empty_locked_head())
    api_client.get_request = AsyncMock()

    add_task = asyncio.create_task(client.add_batch_of_requests([request]))
    await in_flight.wait()

    assert await client.is_finished() is False
    api_client.get_request.assert_not_awaited()

    release.set()
    await add_task


async def test_shared_is_finished_confirms_known_requests_in_bounded_parallel_batches() -> None:
    """`is_finished` confirms unhandled requests concurrently, in batches bounded by `_VERIFICATION_BATCH_SIZE`."""
    client, api_client = _make_shared_client()
    batch_size = ApifyRequestQueueSharedClient._VERIFICATION_BATCH_SIZE
    requests = [Request.from_url(f'https://example.com/{i}') for i in range(batch_size * 2 + 5)]
    requests_by_id = {unique_key_to_request_id(request.unique_key): request for request in requests}

    api_client.batch_add_requests = AsyncMock(return_value=_batch_result_all_processed(requests))
    await client.add_batch_of_requests(requests)

    in_flight = 0
    peak_in_flight = 0

    async def get_request(request_id: str) -> ClientRequest:
        nonlocal in_flight, peak_in_flight
        in_flight += 1
        peak_in_flight = max(peak_in_flight, in_flight)
        # Yield to the loop so the whole batch is in flight before any of its calls completes.
        await asyncio.sleep(0)
        in_flight -= 1
        return _client_request(requests_by_id[request_id], handled_at=datetime.now(tz=UTC))

    api_client.list_and_lock_head = AsyncMock(return_value=_empty_locked_head())
    api_client.get_request = AsyncMock(side_effect=get_request)

    assert await client.is_finished() is True
    assert api_client.get_request.await_count == len(requests)
    assert peak_in_flight == batch_size


async def test_shared_is_finished_does_not_refetch_requests_confirmed_in_an_unfinished_batch() -> None:
    """Requests confirmed handled alongside an unhandled one are not fetched again by the next `is_finished`."""
    client, api_client = _make_shared_client()
    handled, straggler = (Request.from_url(f'https://example.com/{i}') for i in range(2))
    straggler_id = unique_key_to_request_id(straggler.unique_key)

    api_client.batch_add_requests = AsyncMock(return_value=_batch_result_all_processed([handled, straggler]))
    await client.add_batch_of_requests([handled, straggler])

    api_client.list_and_lock_head = AsyncMock(return_value=_empty_locked_head())
    api_client.get_request = AsyncMock(
        side_effect=lambda request_id: _client_request(
            straggler if request_id == straggler_id else handled,
            handled_at=None if request_id == straggler_id else datetime.now(tz=UTC),
        )
    )

    assert await client.is_finished() is False
    assert api_client.get_request.await_count == 2

    api_client.get_request = AsyncMock(return_value=_client_request(straggler, handled_at=datetime.now(tz=UTC)))

    assert await client.is_finished() is True
    api_client.get_request.assert_awaited_once_with(straggler_id)


def _locked_item(request: Request, *, lock_expires_at: datetime) -> LockedRequestQueueHeadItem:
    """Build a single locked head entry for `request` with the given lock expiry."""
    return LockedRequestQueueHeadItem(
        id=unique_key_to_request_id(request.unique_key),
        unique_key=request.unique_key,
        url=request.url,
        method=request.method,
        retry_count=0,
        lock_expires_at=lock_expires_at,
    )


def _locked_head(
    items: Sequence[LockedRequestQueueHeadItem],
    *,
    queue_has_locked_requests: bool = True,
) -> LockedRequestQueueHead:
    """Build a `list_and_lock_head` response wrapping the given locked entries."""
    return LockedRequestQueueHead(
        limit=25,
        queue_modified_at=datetime.now(tz=UTC),
        queue_has_locked_requests=queue_has_locked_requests,
        had_multiple_clients=True,
        lock_secs=180,
        items=list(items),
    )


def _processed(request: Request, *, was_already_handled: bool = False) -> ProcessedRequest:
    """Build the `update_request` result returned by the API for a handled or reclaimed request."""
    return ProcessedRequest(
        id=unique_key_to_request_id(request.unique_key),
        unique_key=request.unique_key,
        was_already_present=True,
        was_already_handled=was_already_handled,
    )


def _client_request_getter(requests: Sequence[Request]) -> Callable[[str], ClientRequest]:
    """Build a `get_request` side effect mapping request IDs back to their API client `Request`."""
    by_id = {
        unique_key_to_request_id(request.unique_key): _client_request(request, handled_at=None) for request in requests
    }
    return lambda request_id: by_id[request_id]


async def test_fetch_next_request_prolongs_expiring_lock() -> None:
    """A request whose lock is about to expire is prolonged, so a handler slower than the batch lock is still safe."""
    client, api_client = _make_shared_client()
    request = Request.from_url('https://example.com/1')
    request_id = unique_key_to_request_id(request.unique_key)
    now = datetime.now(tz=UTC)

    api_client.list_and_lock_head = AsyncMock(
        return_value=_locked_head([_locked_item(request, lock_expires_at=now + timedelta(seconds=30))])
    )
    api_client.get_request = AsyncMock(return_value=_client_request(request, handled_at=None))
    api_client.prolong_request_lock = AsyncMock(
        return_value=RequestLockInfo(lock_expires_at=now + timedelta(seconds=180))
    )

    fetched = await client.fetch_next_request()

    assert fetched is not None
    assert fetched.unique_key == request.unique_key
    api_client.prolong_request_lock.assert_awaited_once()
    assert api_client.prolong_request_lock.await_args is not None
    assert api_client.prolong_request_lock.await_args.args[0] == request_id


async def test_fetch_next_request_keeps_fresh_lock() -> None:
    """A request still holding most of its batch lock is handed out as it is, without paying for a lock prolong."""
    client, api_client = _make_shared_client()
    request = Request.from_url('https://example.com/1')
    future = datetime.now(tz=UTC) + timedelta(seconds=180)

    api_client.list_and_lock_head = AsyncMock(
        return_value=_locked_head([_locked_item(request, lock_expires_at=future)])
    )
    api_client.get_request = AsyncMock(return_value=_client_request(request, handled_at=None))
    api_client.prolong_request_lock = AsyncMock(return_value=RequestLockInfo(lock_expires_at=future))

    fetched = await client.fetch_next_request()

    assert fetched is not None
    assert fetched.unique_key == request.unique_key
    api_client.prolong_request_lock.assert_not_awaited()


async def test_fetch_next_request_skips_expired_lock() -> None:
    """A queued head entry whose lock already lapsed is skipped in favour of the next entry with a live lock."""
    client, api_client = _make_shared_client()
    expired = Request.from_url('https://example.com/expired')
    valid = Request.from_url('https://example.com/valid')
    now = datetime.now(tz=UTC)

    api_client.list_and_lock_head = AsyncMock(
        return_value=_locked_head(
            [
                _locked_item(expired, lock_expires_at=now - timedelta(seconds=60)),
                _locked_item(valid, lock_expires_at=now + timedelta(seconds=180)),
            ]
        )
    )
    api_client.get_request = AsyncMock(side_effect=_client_request_getter([expired, valid]))
    api_client.prolong_request_lock = AsyncMock(
        return_value=RequestLockInfo(lock_expires_at=now + timedelta(seconds=180))
    )

    fetched = await client.fetch_next_request()

    assert fetched is not None
    assert fetched.unique_key == valid.unique_key
    # The expired request is skipped rather than re-processed, and the live-lock one needs no prolong.
    api_client.prolong_request_lock.assert_not_awaited()


async def test_fetch_next_request_does_not_rehand_in_progress() -> None:
    """A request already in progress is not handed out again even if the platform re-lists it after a lock lapse."""
    client, api_client = _make_shared_client()
    request = Request.from_url('https://example.com/1')
    future = datetime.now(tz=UTC) + timedelta(seconds=180)

    # The platform keeps returning the same locked request on every head listing.
    api_client.list_and_lock_head = AsyncMock(
        return_value=_locked_head([_locked_item(request, lock_expires_at=future)])
    )
    api_client.get_request = AsyncMock(return_value=_client_request(request, handled_at=None))
    api_client.prolong_request_lock = AsyncMock(return_value=RequestLockInfo(lock_expires_at=future))

    first = await client.fetch_next_request()
    second = await client.fetch_next_request()

    assert first is not None
    assert first.unique_key == request.unique_key
    assert second is None


async def test_fetch_next_request_skips_when_lock_prolong_fails() -> None:
    """A request whose lock cannot be prolonged is skipped and released, so a later fetch can still hand it out."""
    client, api_client = _make_shared_client()
    request = Request.from_url('https://example.com/1')
    now = datetime.now(tz=UTC)

    # The lock is about to expire, so every fetch of this request goes through a prolong.
    api_client.list_and_lock_head = AsyncMock(
        return_value=_locked_head([_locked_item(request, lock_expires_at=now + timedelta(seconds=30))])
    )
    api_client.get_request = AsyncMock(return_value=_client_request(request, handled_at=None))
    api_client.prolong_request_lock = AsyncMock(
        side_effect=[RuntimeError('lock lost'), RequestLockInfo(lock_expires_at=now + timedelta(seconds=180))]
    )

    first = await client.fetch_next_request()
    second = await client.fetch_next_request()

    assert first is None
    assert second is not None
    assert second.unique_key == request.unique_key


async def test_fetch_next_request_skips_when_lock_not_reacquired() -> None:
    """A `None` from `prolong_request_lock` (lock not re-acquired) is a skip, not a successful hand-out."""
    client, api_client = _make_shared_client()
    request = Request.from_url('https://example.com/1')
    now = datetime.now(tz=UTC)

    # The lock is about to expire, so every fetch of this request goes through a prolong.
    api_client.list_and_lock_head = AsyncMock(
        return_value=_locked_head([_locked_item(request, lock_expires_at=now + timedelta(seconds=30))])
    )
    api_client.get_request = AsyncMock(return_value=_client_request(request, handled_at=None))
    # First fetch: lock not re-acquired (`None`); second: re-acquired.
    api_client.prolong_request_lock = AsyncMock(
        side_effect=[None, RequestLockInfo(lock_expires_at=now + timedelta(seconds=180))]
    )

    first = await client.fetch_next_request()
    second = await client.fetch_next_request()

    assert first is None
    assert second is not None
    assert second.unique_key == request.unique_key


async def test_fetch_next_request_retries_locked_request_not_found_yet() -> None:
    """A locked request that `get_request` cannot find yet is returned by the next fetch."""
    client, api_client = _make_shared_client()
    request = Request.from_url('https://example.com/1')
    future = datetime.now(tz=UTC) + timedelta(seconds=180)

    # Like the platform, the head lists the request once; later listings skip it while this client holds the lock.
    api_client.list_and_lock_head = AsyncMock(
        side_effect=chain(
            [_locked_head([_locked_item(request, lock_expires_at=future)])],
            repeat(_empty_locked_head(queue_has_locked_requests=True)),
        )
    )
    api_client.get_request = AsyncMock(side_effect=[None, _client_request(request, handled_at=None)])

    first = await client.fetch_next_request()
    second = await client.fetch_next_request()

    assert first is None
    assert second is not None
    assert second.unique_key == request.unique_key


async def test_fetch_next_request_retries_uncached_request_not_found_yet() -> None:
    """A locked request evicted from the cache that `get_request` cannot find yet is retried by a later fetch."""
    api_client = AsyncMock()
    metadata = _make_metadata()
    # A single-entry cache makes listing the second request evict the first.
    client = ApifyRequestQueueSharedClient(
        api_client=api_client,
        metadata=metadata,
        cache_size=1,
        metadata_getter=AsyncMock(return_value=metadata),
    )
    evicted = Request.from_url('https://example.com/1')
    cached = Request.from_url('https://example.com/2')
    evicted_id = unique_key_to_request_id(evicted.unique_key)
    future = datetime.now(tz=UTC) + timedelta(seconds=180)

    api_client.list_and_lock_head = AsyncMock(
        side_effect=chain(
            [
                _locked_head(
                    [_locked_item(evicted, lock_expires_at=future), _locked_item(cached, lock_expires_at=future)]
                )
            ],
            repeat(_empty_locked_head(queue_has_locked_requests=True)),
        )
    )
    api_client.prolong_request_lock = AsyncMock(return_value=RequestLockInfo(lock_expires_at=future))
    evicted_lookups = iter([None, _client_request(evicted, handled_at=None), _client_request(evicted, handled_at=None)])
    api_client.get_request = AsyncMock(
        side_effect=lambda request_id: (
            next(evicted_lookups) if request_id == evicted_id else _client_request(cached, handled_at=None)
        )
    )

    first = await client.fetch_next_request()
    second = await client.fetch_next_request()
    # Only the evicted ID is left in the local head; the crawler fetches again only while the RQ reports non-empty.
    empty_before_third = await client.is_empty()
    third = await client.fetch_next_request()

    assert first is None
    assert second is not None
    assert second.unique_key == cached.unique_key
    assert empty_before_third is False
    assert third is not None
    assert third.unique_key == evicted.unique_key


@pytest.mark.parametrize(
    'error',
    [
        pytest.param(ConnectionError('Connection lost'), id='failed'),
        pytest.param(asyncio.CancelledError(), id='cancelled'),
    ],
)
@pytest.mark.parametrize(
    'access',
    [
        pytest.param('single', id='single'),
        pytest.param('shared', id='shared'),
    ],
)
async def test_fetch_next_request_hands_back_request_when_read_fails(access: str, error: BaseException) -> None:
    """A request whose read raises is fetched again after the rest of the RQ."""
    client, api_client = _make_single_client() if access == 'single' else _make_shared_client()
    failing = Request.from_url('https://example.com/1')
    other = Request.from_url('https://example.com/2')
    future = datetime.now(tz=UTC) + timedelta(seconds=180)

    # Both requests are listed once, so the failing one can only come back from the local head.
    api_client.list_head = AsyncMock(
        side_effect=chain([_head(_head_item(failing), _head_item(other))], repeat(_head()))
    )
    api_client.list_and_lock_head = AsyncMock(
        side_effect=chain(
            [
                _locked_head(
                    [_locked_item(failing, lock_expires_at=future), _locked_item(other, lock_expires_at=future)]
                )
            ],
            repeat(_empty_locked_head(queue_has_locked_requests=True)),
        )
    )
    api_client.get_request = AsyncMock(
        side_effect=[error, _client_request(other, handled_at=None), _client_request(failing, handled_at=None)]
    )

    with pytest.raises(type(error)):
        await client.fetch_next_request()
    second = await client.fetch_next_request()
    third = await client.fetch_next_request()

    assert second is not None
    assert second.unique_key == other.unique_key
    assert third is not None
    assert third.unique_key == failing.unique_key
    read_ids = [call.args[0] for call in api_client.get_request.await_args_list]
    assert read_ids == [unique_key_to_request_id(request.unique_key) for request in (failing, other, failing)]


async def test_fetch_next_request_hands_back_request_when_lock_prolong_is_cancelled() -> None:
    """A request whose fetch is cancelled while its lock is prolonged is returned by the next fetch."""
    client, api_client = _make_shared_client()
    request = Request.from_url('https://example.com/1')
    now = datetime.now(tz=UTC)

    api_client.list_and_lock_head = AsyncMock(
        side_effect=chain(
            [_locked_head([_locked_item(request, lock_expires_at=now + timedelta(seconds=30))])],
            repeat(_empty_locked_head(queue_has_locked_requests=True)),
        )
    )
    api_client.get_request = AsyncMock(return_value=_client_request(request, handled_at=None))
    api_client.prolong_request_lock = AsyncMock(
        side_effect=[asyncio.CancelledError(), RequestLockInfo(lock_expires_at=now + timedelta(seconds=180))]
    )

    with pytest.raises(asyncio.CancelledError):
        await client.fetch_next_request()
    fetched = await client.fetch_next_request()

    assert fetched is not None
    assert fetched.unique_key == request.unique_key


async def test_is_finished_false_while_request_in_progress() -> None:
    """`is_finished` stays False while a fetched request is still in progress, even if the head lists empty."""
    client, api_client = _make_shared_client()
    request = Request.from_url('https://example.com/1')
    future = datetime.now(tz=UTC) + timedelta(seconds=180)

    api_client.list_and_lock_head = AsyncMock(
        side_effect=[
            _locked_head([_locked_item(request, lock_expires_at=future)]),
            # In-progress request stays locked: head lists empty, no locked requests reported.
            _locked_head([], queue_has_locked_requests=False),
        ]
    )
    api_client.get_request = AsyncMock(return_value=_client_request(request, handled_at=None))
    api_client.prolong_request_lock = AsyncMock(return_value=RequestLockInfo(lock_expires_at=future))

    fetched = await client.fetch_next_request()

    assert fetched is not None
    assert await client.is_finished() is False


async def test_mark_request_as_handled_clears_in_progress() -> None:
    """Marking a fetched request handled stops tracking it as in progress, so the queue can finish."""
    client, api_client = _make_shared_client()
    request = Request.from_url('https://example.com/1')
    request_id = unique_key_to_request_id(request.unique_key)
    future = datetime.now(tz=UTC) + timedelta(seconds=180)

    api_client.list_and_lock_head = AsyncMock(
        return_value=_locked_head([_locked_item(request, lock_expires_at=future)])
    )
    api_client.get_request = AsyncMock(return_value=_client_request(request, handled_at=None))
    api_client.prolong_request_lock = AsyncMock(return_value=RequestLockInfo(lock_expires_at=future))
    api_client.update_request = AsyncMock(return_value=_processed(request))

    fetched = await client.fetch_next_request()

    assert fetched is not None
    assert request_id in client._requests_in_progress

    await client.mark_request_as_handled(fetched)

    assert request_id not in client._requests_in_progress


async def test_reclaim_request_frees_in_progress() -> None:
    """Reclaiming a fetched request stops tracking it as in progress so it can be handed out again."""
    client, api_client = _make_shared_client()
    request = Request.from_url('https://example.com/1')
    request_id = unique_key_to_request_id(request.unique_key)
    future = datetime.now(tz=UTC) + timedelta(seconds=180)

    api_client.list_and_lock_head = AsyncMock(
        return_value=_locked_head([_locked_item(request, lock_expires_at=future)])
    )
    api_client.get_request = AsyncMock(return_value=_client_request(request, handled_at=None))
    api_client.prolong_request_lock = AsyncMock(return_value=RequestLockInfo(lock_expires_at=future))
    api_client.update_request = AsyncMock(return_value=_processed(request))

    first = await client.fetch_next_request()

    assert first is not None
    assert request_id in client._requests_in_progress

    await client.reclaim_request(first)

    assert request_id not in client._requests_in_progress

    # After reclaim the same request is eligible to be handed out again.
    second = await client.fetch_next_request()

    assert second is not None
    assert second.unique_key == request.unique_key


def _head_item(request: Request) -> RequestQueueHeadItem:
    """Build a `list_head` item for the given request."""
    return RequestQueueHeadItem(
        id=unique_key_to_request_id(request.unique_key),
        unique_key=request.unique_key,
        url=request.url,
        method=request.method,
        retry_count=0,
    )


def _head(*items: RequestQueueHeadItem) -> RequestQueueHead:
    """Build a `list_head` response wrapping the given items."""
    return RequestQueueHead(
        limit=200,
        queue_modified_at=datetime.now(tz=UTC),
        had_multiple_clients=False,
        items=list(items),
    )


@pytest.mark.parametrize('forefront', [pytest.param(False, id='default'), pytest.param(True, id='forefront')])
async def test_single_reclaimed_request_kept_pending_while_head_lags(*, forefront: bool) -> None:
    """A reclaimed request stays locally pending in single mode while the platform head listing lags behind it."""
    client, api_client = _make_single_client()
    request = Request.from_url('https://example.com/1')

    # The head serves the request once, then lags behind the reclaim and keeps listing empty.
    api_client.list_head = AsyncMock(side_effect=chain([_head(_head_item(request))], repeat(_head())))
    api_client.get_request = AsyncMock(return_value=_client_request(request, handled_at=None))
    api_client.update_request = AsyncMock(return_value=_request_registration(request, was_already_handled=False))

    fetched = await client.fetch_next_request()

    assert fetched is not None

    await client.reclaim_request(fetched, forefront=forefront)

    # A True here would let `AutoscaledPool` end the run while the request is still pending on the platform.
    assert await client.is_empty() is False
    assert await client.is_finished() is False

    refetched = await client.fetch_next_request()

    assert refetched is not None
    assert refetched.unique_key == request.unique_key


@pytest.mark.parametrize(
    ('forefront', 'expected_order'),
    [
        pytest.param(False, ['https://example.com/2', 'https://example.com/1'], id='default'),
        pytest.param(True, ['https://example.com/1', 'https://example.com/2'], id='forefront'),
    ],
)
async def test_single_reclaimed_request_position_follows_forefront(
    *,
    forefront: bool,
    expected_order: list[str],
) -> None:
    """A reclaimed request re-enters the local head estimate at the top with `forefront`, at the bottom without it."""
    client, api_client = _make_single_client()
    first = Request.from_url('https://example.com/1')
    second = Request.from_url('https://example.com/2')

    # The head serves both requests once, then lags behind the reclaim and keeps listing empty.
    api_client.list_head = AsyncMock(side_effect=chain([_head(_head_item(first), _head_item(second))], repeat(_head())))
    api_client.get_request = AsyncMock(side_effect=_client_request_getter([first, second]))
    api_client.update_request = AsyncMock(return_value=_request_registration(first, was_already_handled=False))

    fetched = await client.fetch_next_request()

    assert fetched is not None
    assert fetched.url == first.url

    await client.reclaim_request(fetched, forefront=forefront)

    first_served = await client.fetch_next_request()
    second_served = await client.fetch_next_request()

    assert first_served is not None
    assert second_served is not None
    assert [first_served.url, second_served.url] == expected_order


async def test_single_reclaimed_request_finishes_queue_once_handled() -> None:
    """The head entry a reclaim leaves behind is drained, so the queue still reports finished once handled."""
    client, api_client = _make_single_client()
    request = Request.from_url('https://example.com/1')

    api_client.list_head = AsyncMock(side_effect=chain([_head(_head_item(request))], repeat(_head())))
    api_client.get_request = AsyncMock(return_value=_client_request(request, handled_at=None))
    api_client.update_request = AsyncMock(return_value=_request_registration(request, was_already_handled=False))

    fetched = await client.fetch_next_request()

    assert fetched is not None

    await client.reclaim_request(fetched)

    refetched = await client.fetch_next_request()

    assert refetched is not None

    await client.mark_request_as_handled(refetched)

    assert await client.is_finished() is True


def _api_metadata(**fields: Any) -> RequestQueueResource:
    """Build the RQ metadata the API returns, with the given fields overridden."""
    return RequestQueueResource.model_validate(storage_payload('RequestQueue', 'test-rq-id', **fields)['data'])


@pytest.mark.parametrize('access', [pytest.param('single', id='single'), pytest.param('shared', id='shared')])
async def test_open_by_id_returns_client_with_api_metadata(
    httpserver: HTTPServer,
    access: Literal['single', 'shared'],
) -> None:
    """Opening an RQ by ID returns a client whose metadata comes from the API."""
    httpserver.expect_request(storage_path('RequestQueue', 'rq-id'), method='GET').respond_with_json(
        storage_payload('RequestQueue', 'rq-id', name='my-rq', totalRequestCount=3, pendingRequestCount=3)
    )

    client = await ApifyRequestQueueClient.open(
        id='rq-id', name=None, alias=None, configuration=api_configuration(httpserver), access=access
    )
    metadata = await client.get_metadata()

    assert metadata.id == 'rq-id'
    assert metadata.name == 'my-rq'
    assert metadata.total_request_count == 3
    assert metadata.pending_request_count == 3


async def test_open_raises_when_metadata_cannot_be_read(httpserver: HTTPServer) -> None:
    """An RQ whose metadata the API does not return right after it was opened raises `ValueError`."""
    httpserver.expect_request(
        collection_path('RequestQueue'), method='POST', query_string={'name': 'my-rq'}
    ).respond_with_json(storage_payload('RequestQueue', 'named-id', name='my-rq'), status=201)
    httpserver.expect_request(storage_path('RequestQueue', 'named-id'), method='GET').respond_with_json(
        not_found_payload(), status=404
    )

    with pytest.raises(ValueError, match='Failed to retrieve request queue metadata from the API'):
        await ApifyRequestQueueClient.open(
            id=None, name='my-rq', alias=None, configuration=api_configuration(httpserver)
        )


def test_unsupported_access_raises() -> None:
    """An access mode other than `single` and `shared` raises `RuntimeError`."""
    with pytest.raises(RuntimeError, match='Unsupported access type: exclusive'):
        ApifyRequestQueueClient(
            api_client=AsyncMock(),
            metadata=_make_metadata(),
            access='exclusive',  # ty: ignore[invalid-argument-type]
        )


async def test_purge_raises_not_implemented() -> None:
    """Purging an RQ on the platform is not supported."""
    client = ApifyRequestQueueClient(api_client=AsyncMock(), metadata=_make_metadata())

    with pytest.raises(NotImplementedError, match='Purging the request queue is not supported'):
        await client.purge()


async def test_drop_deletes_the_queue() -> None:
    """Dropping the RQ deletes it through the API."""
    api_client = AsyncMock()
    client = ApifyRequestQueueClient(api_client=api_client, metadata=_make_metadata())

    await client.drop()

    api_client.delete.assert_awaited_once_with()


async def test_get_metadata_raises_when_queue_is_missing() -> None:
    """Metadata of an RQ that the API no longer returns raises `ValueError`."""
    api_client = AsyncMock()
    api_client.get.return_value = None
    client = ApifyRequestQueueClient(api_client=api_client, metadata=_make_metadata())

    with pytest.raises(ValueError, match='Failed to fetch request queue metadata from the API'):
        await client.get_metadata()


async def test_get_metadata_covers_api_propagation_delay_with_local_counts() -> None:
    """Counts the API has not caught up with yet are taken from what this client did locally."""
    api_client = AsyncMock()
    api_client.list_requests.return_value = SimpleNamespace(items=[])
    requests = [Request.from_url('https://example.com/1'), Request.from_url('https://example.com/2')]
    api_client.batch_add_requests.return_value = _batch_result_all_processed(requests)
    api_client.update_request.return_value = _request_registration(requests[0], was_already_handled=False)
    client = ApifyRequestQueueClient(api_client=api_client, metadata=_make_metadata())

    await client.add_batch_of_requests(requests)
    await client.mark_request_as_handled(requests[0])
    api_client.get.return_value = _api_metadata(hadMultipleClients=True, stats=None)
    metadata = await client.get_metadata()

    assert metadata.total_request_count == 2
    assert metadata.handled_request_count == 1
    assert metadata.pending_request_count == 0
    assert metadata.had_multiple_clients is True
    assert metadata.stats == RequestQueueStats()


_REQUEST = Request.from_url('https://example.com/delegated')


@pytest.mark.parametrize(
    ('access', 'implementation_name'),
    [
        pytest.param('single', 'ApifyRequestQueueSingleClient', id='single'),
        pytest.param('shared', 'ApifyRequestQueueSharedClient', id='shared'),
    ],
)
@pytest.mark.parametrize(
    ('method', 'args', 'kwargs'),
    [
        pytest.param('add_batch_of_requests', ([_REQUEST],), {'forefront': True}, id='add-batch-of-requests'),
        pytest.param('fetch_next_request', (), {}, id='fetch-next-request'),
        pytest.param('mark_request_as_handled', (_REQUEST,), {}, id='mark-request-as-handled'),
        pytest.param('get_request', (_REQUEST.unique_key,), {}, id='get-request'),
        pytest.param('reclaim_request', (_REQUEST,), {'forefront': True}, id='reclaim-request'),
        pytest.param('is_empty', (), {}, id='is-empty'),
        pytest.param('is_finished', (), {}, id='is-finished'),
    ],
)
async def test_queue_operations_go_to_the_client_of_the_access_mode(
    monkeypatch: pytest.MonkeyPatch,
    *,
    access: Literal['single', 'shared'],
    implementation_name: str,
    method: str,
    args: tuple,
    kwargs: dict,
) -> None:
    """Each queue operation is answered by the client for the chosen access mode."""
    implementation = AsyncMock()
    monkeypatch.setattr(
        f'apify.storage_clients._apify._request_queue_client.{implementation_name}',
        Mock(return_value=implementation),
    )
    client = ApifyRequestQueueClient(api_client=AsyncMock(), metadata=_make_metadata(), access=access)

    result = await getattr(client, method)(*args, **kwargs)

    getattr(implementation, method).assert_awaited_once_with(*args, **kwargs)
    assert result is getattr(implementation, method).return_value


def _single_client_with_empty_queue() -> tuple[ApifyRequestQueueSingleClient, AsyncMock]:
    """Create a single-access client over an RQ that holds nothing yet on the platform."""
    client, api_client = _make_single_client()
    api_client.list_requests = AsyncMock(return_value=SimpleNamespace(items=[]))
    api_client.list_head = AsyncMock(return_value=_head())
    api_client.batch_add_requests = AsyncMock(side_effect=lambda requests, **_: _batch_result_all_processed(requests))
    return client, api_client


async def test_single_deduplicates_against_requests_already_in_the_queue() -> None:
    """Requests already in the RQ when the client starts are deduplicated locally, without another API call."""
    client, api_client = _make_single_client()
    handled = Request.from_url('https://example.com/handled')
    pending = Request.from_url('https://example.com/pending')
    api_client.list_requests = AsyncMock(
        return_value=SimpleNamespace(
            items=[
                _client_request(handled, handled_at=datetime.now(tz=UTC)),
                _client_request(pending, handled_at=None),
                ClientRequest.model_validate(Request.from_url('https://example.com/no-id').model_dump(by_alias=True)),
            ]
        )
    )
    api_client.batch_add_requests = AsyncMock()

    response = await client.add_batch_of_requests([handled, pending])

    api_client.batch_add_requests.assert_not_awaited()
    processed = {request.unique_key: request for request in response.processed_requests}
    assert processed[handled.unique_key].was_already_present is True
    assert processed[handled.unique_key].was_already_handled is True
    assert processed[pending.unique_key].was_already_present is True
    assert processed[pending.unique_key].was_already_handled is False


async def test_single_forefront_request_is_fetched_first() -> None:
    """A request added with `forefront=True` is handed out before the requests added earlier."""
    client, _ = _single_client_with_empty_queue()
    first = Request.from_url('https://example.com/first')
    urgent = Request.from_url('https://example.com/urgent')

    await client.add_batch_of_requests([first])
    await client.add_batch_of_requests([urgent], forefront=True)

    fetched = await client.fetch_next_request()
    assert fetched is not None
    assert fetched.unique_key == urgent.unique_key


async def test_single_get_request_reads_unknown_request_from_platform_once() -> None:
    """A request this client has not seen is read from the platform and then served from the local cache."""
    client, api_client = _make_single_client()
    request = Request.from_url('https://example.com/1')
    api_client.get_request = AsyncMock(return_value=_client_request(request, handled_at=None))

    first = await client.get_request(request.unique_key)
    second = await client.get_request(request.unique_key)

    assert first is not None
    assert first.unique_key == request.unique_key
    assert second is first
    api_client.get_request.assert_awaited_once_with(unique_key_to_request_id(request.unique_key))


async def test_single_get_request_remembers_handled_request() -> None:
    """A request the platform reports as handled is returned, and adding it again is deduplicated locally."""
    client, api_client = _single_client_with_empty_queue()
    request = Request.from_url('https://example.com/1')
    api_client.get_request = AsyncMock(return_value=_client_request(request, handled_at=datetime.now(tz=UTC)))

    fetched = await client.get_request(request.unique_key)
    response = await client.add_batch_of_requests([request])

    assert fetched is not None
    assert fetched.was_already_handled is True
    api_client.batch_add_requests.assert_not_awaited()
    (processed,) = response.processed_requests
    assert processed.was_already_handled is True


async def test_single_get_request_returns_none_for_unknown_request() -> None:
    """A request that the platform does not know is reported as `None`."""
    client, api_client = _make_single_client()
    api_client.get_request = AsyncMock(return_value=None)

    assert await client.get_request('https://example.com/missing') is None


async def test_single_fetch_skips_head_request_missing_on_platform() -> None:
    """A head entry the platform can no longer return is skipped and the next request is handed out."""
    client, api_client = _make_single_client()
    gone = Request.from_url('https://example.com/gone')
    present = Request.from_url('https://example.com/present')
    api_client.list_head = AsyncMock(side_effect=[_head(_head_item(gone), _head_item(present)), _head()])
    api_client.get_request = AsyncMock(
        side_effect=lambda request_id: (
            None
            if request_id == unique_key_to_request_id(gone.unique_key)
            else _client_request(present, handled_at=None)
        )
    )

    fetched = await client.fetch_next_request()

    assert fetched is not None
    assert fetched.unique_key == present.unique_key


async def test_single_request_listed_in_head_and_added_locally_is_handed_out_once() -> None:
    """A request both added by this client and listed by the platform head is handed out only once."""
    client, api_client = _single_client_with_empty_queue()
    request = Request.from_url('https://example.com/1')
    api_client.list_head = AsyncMock(return_value=_head(_head_item(request)))

    await client.add_batch_of_requests([request])
    fetched = await client.fetch_next_request()

    assert fetched is not None
    assert await client.is_empty() is True
    assert await client.fetch_next_request() is None


async def test_single_handled_request_still_listed_in_head_is_not_handed_out_again() -> None:
    """A request handled locally but still listed by a lagging platform head is not handed out again."""
    client, api_client = _single_client_with_empty_queue()
    request = Request.from_url('https://example.com/1')
    api_client.update_request = AsyncMock(return_value=_request_registration(request, was_already_handled=False))

    await client.add_batch_of_requests([request])
    fetched = await client.fetch_next_request()
    assert fetched is not None
    await client.mark_request_as_handled(fetched)
    api_client.list_head = AsyncMock(return_value=_head(_head_item(request)))

    assert await client.fetch_next_request() is None
    assert await client.is_finished() is True


async def test_single_marking_a_request_handled_twice_counts_it_once() -> None:
    """Marking an already handled request again updates the platform but does not count it twice."""
    client, api_client = _single_client_with_empty_queue()
    request = Request.from_url('https://example.com/1')
    api_client.update_request = AsyncMock(return_value=_request_registration(request, was_already_handled=False))

    await client.add_batch_of_requests([request])
    fetched = await client.fetch_next_request()
    assert fetched is not None
    await client.mark_request_as_handled(fetched)
    await client.mark_request_as_handled(fetched)

    assert api_client.update_request.await_count == 2
    assert client.metadata.handled_request_count == 1
    assert client.metadata.pending_request_count == 0


async def test_single_failed_mark_request_as_handled_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    """A failed API update while marking a request as handled is logged and reported as `None`."""
    client, api_client = _make_single_client()
    request = Request.from_url('https://example.com/1')
    api_client.update_request = AsyncMock(side_effect=RuntimeError('boom'))

    with caplog.at_level(logging.ERROR):
        assert await client.mark_request_as_handled(request) is None

    assert f'Error marking request {request.unique_key} as handled.' in caplog.messages


async def test_single_reclaiming_handled_request_makes_it_pending_again() -> None:
    """Reclaiming a request the platform had as handled clears `handled_at` and moves the count back to pending."""
    client, api_client = _single_client_with_empty_queue()
    request = Request.from_url('https://example.com/1')
    await client.add_batch_of_requests([request])
    fetched = await client.fetch_next_request()
    assert fetched is not None
    api_client.update_request = AsyncMock(return_value=_request_registration(request, was_already_handled=False))
    await client.mark_request_as_handled(fetched)
    assert client.metadata.handled_request_count == 1

    api_client.update_request = AsyncMock(return_value=_request_registration(request, was_already_handled=True))
    processed = await client.reclaim_request(fetched)

    assert processed is not None
    assert fetched.handled_at is None
    assert client.metadata.handled_request_count == 0
    assert client.metadata.pending_request_count == 1


async def test_single_failed_reclaim_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    """A failed API update while reclaiming a request is logged and reported as `None`."""
    client, api_client = _make_single_client()
    request = Request.from_url('https://example.com/1')
    api_client.update_request = AsyncMock(side_effect=RuntimeError('boom'))

    with caplog.at_level(logging.ERROR):
        assert await client.reclaim_request(request) is None

    assert f'Error reclaiming request {request.unique_key}' in caplog.messages
