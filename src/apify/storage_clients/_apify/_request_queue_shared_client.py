from __future__ import annotations

import asyncio
from collections import deque
from datetime import UTC, datetime, timedelta
from logging import getLogger
from typing import TYPE_CHECKING, Any, Final

from cachetools import LRUCache

from apify_client._models import RequestResource, RequestWithoutId
from crawlee.storage_clients.models import AddRequestsResponse, ProcessedRequest, RequestQueueMetadata

from ._models import ApifyRequestQueueMetadata, CachedRequest, RequestQueueHead
from ._utils import (
    MAX_UNPROCESSED_REQUESTS_RETRIES,
    UNPROCESSED_REQUESTS_RETRY_DELAY_SECS,
    resolve_awaited_in_flight,
    settle_pending_addition,
    to_crawlee_request,
    unique_key_to_request_id,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine, Sequence

    from apify_client._resource_clients import RequestQueueClientAsync
    from crawlee.storage_clients.models import UnprocessedRequest

    from apify import Request

logger = getLogger(__name__)


class ApifyRequestQueueSharedClient:
    """Internal request queue client implementation for multi-consumer scenarios on the Apify platform.

    This implementation is optimized for scenarios where multiple clients concurrently fetch and process requests
    from the same queue. It makes more frequent API calls to ensure consistency across all consumers and uses
    request locking to prevent duplicate processing.

    This class is used internally by `ApifyRequestQueueClient` when `access='shared'` is specified.

    Public methods are not individually documented as they implement the interface defined in `RequestQueueClient`.
    """

    _DEFAULT_LOCK_TIME: Final[timedelta] = timedelta(minutes=3)
    """The default lock time for requests in the queue."""

    _MIN_LOCK_TIME_AT_HANDOFF: Final[timedelta] = _DEFAULT_LOCK_TIME / 2
    """The lock window a request must still have left when handed to a consumer, otherwise its lock is prolonged.

    Requests are locked in batches by `list_and_lock_head`, so a request handed out shortly after the batch was
    listed still has almost the whole lock window left and needs no prolonging. Only a request whose window already
    shrank below this threshold gets a fresh lock, which keeps the extra API write (and its cost) off the common path.
    Every request is therefore handed out with at least this much lock time, comfortably covering the default Crawlee
    `request_handler_timeout` of one minute.
    """

    _VERIFICATION_BATCH_SIZE: Final[int] = 10
    """How many requests `is_finished` confirms with the platform in parallel."""

    def __init__(
        self,
        *,
        api_client: RequestQueueClientAsync,
        metadata: RequestQueueMetadata,
        cache_size: int,
        metadata_getter: Callable[[], Coroutine[Any, Any, ApifyRequestQueueMetadata]],
    ) -> None:
        """Initialize a new shared request queue client instance.

        Use `ApifyRequestQueueClient.open(access='shared')` instead of calling this directly.

        Args:
            api_client: The Apify API client for request queue operations.
            metadata: Initial metadata for the request queue.
            cache_size: Maximum number of requests to cache locally.
            metadata_getter: Async function to fetch current metadata from the API.
        """
        self.metadata = metadata
        """Current metadata for the request queue."""

        self._metadata_getter = metadata_getter
        """Async function to fetch the latest metadata from the API."""

        self._api_client = api_client
        """The Apify API client for communication with Apify platform."""

        self._queue_head = deque[str]()
        """Local cache of request IDs from the request queue head for efficient fetching."""

        self._requests_in_progress = set[str]()
        """Request IDs handed to a consumer and not yet handled or reclaimed, tracked to avoid double-handing."""

        self._requests_cache: LRUCache[str, CachedRequest] = LRUCache(maxsize=cache_size)
        """LRU cache storing request objects, keyed by request ID."""

        self._requests_being_added: dict[str, asyncio.Future[bool]] = {}
        """In-flight `add_batch_of_requests` markers, keyed by request ID.

        Coordinates only concurrent `add_batch_of_requests` calls sharing this one client instance (e.g. several
        producer coroutines adding requests in the same process). It does not coordinate separate client instances
        or processes, which each keep their own markers; deduplication across clients still relies on the platform.

        Each future resolves once the platform call that is adding the request settles: `True` if the request was
        committed, `False` otherwise. A concurrent call adding the same request awaits the future instead of
        re-sending it, which avoids a duplicate platform write while still avoiding false success when the original
        add fails.
        """

        self._unhandled_request_ids = set[str]()
        """IDs of locally known requests not yet confirmed handled, maintained by `_cache_request`.

        An index over `_requests_cache` so that `is_finished` verification does not have to walk the whole cache,
        which holds up to a million entries and is consulted on every poll of the crawler's finished check.
        """

        self._queue_has_locked_requests: bool | None = None
        """Whether the queue contains requests currently locked by other clients."""

        self._should_check_for_forefront_requests = False
        """Flag indicating whether to refresh the queue head to check for newly added forefront requests."""

        self._fetch_lock = asyncio.Lock()
        """Lock to prevent race conditions during concurrent fetch operations."""

    async def add_batch_of_requests(
        self,
        requests: Sequence[Request],
        *,
        forefront: bool = False,
    ) -> AddRequestsResponse:
        """Specific implementation of this method for the RQ shared access mode."""
        loop = asyncio.get_running_loop()
        pending_requests = list(requests)
        all_processed_requests: list[ProcessedRequest] = []
        seen_processed_keys: set[str] = set()
        sticky_unprocessed: list[UnprocessedRequest] = []
        unprocessed_by_key: dict[str, UnprocessedRequest] = {}
        final_unprocessed: list[UnprocessedRequest] = []
        has_committed = False

        for attempt in range(MAX_UNPROCESSED_REQUESTS_RETRIES + 1):
            if not pending_requests:
                break

            (
                processed_this_attempt,
                attempt_unprocessed,
                retryable_keys,
                committed_any,
                attempt_failed,
            ) = await self._add_batch_attempt(
                pending_requests,
                forefront=forefront,
                loop=loop,
                has_committed=has_committed,
                unprocessed_by_key=unprocessed_by_key,
                seen_processed_keys=seen_processed_keys,
            )
            has_committed = has_committed or committed_any
            all_processed_requests.extend(processed_this_attempt)

            pending_keys = {request.unique_key for request in pending_requests}
            next_retry_keys = retryable_keys & pending_keys
            sticky_unprocessed.extend(u for u in attempt_unprocessed if u.unique_key not in next_retry_keys)
            final_unprocessed = [u for u in attempt_unprocessed if u.unique_key in next_retry_keys]
            unprocessed_by_key.update({u.unique_key: u for u in final_unprocessed})

            if attempt_failed:
                break

            pending_requests = [request for request in pending_requests if request.unique_key in next_retry_keys]
            if not pending_requests:
                break
            if attempt < MAX_UNPROCESSED_REQUESTS_RETRIES:
                await asyncio.sleep(UNPROCESSED_REQUESTS_RETRY_DELAY_SECS * (2**attempt))

        return AddRequestsResponse(
            unprocessed_requests=[*sticky_unprocessed, *final_unprocessed],
            processed_requests=all_processed_requests,
        )

    async def _add_batch_attempt(
        self,
        pending_requests: list[Request],
        *,
        forefront: bool,
        loop: asyncio.AbstractEventLoop,
        has_committed: bool,
        unprocessed_by_key: dict[str, UnprocessedRequest],
        seen_processed_keys: set[str],
    ) -> tuple[list[ProcessedRequest], list[UnprocessedRequest], set[str], bool, bool]:
        """Execute one batch-add attempt."""
        # Do not try to add previously added requests to avoid pointless expensive calls to API
        new_requests: list[Request] = []
        already_present_requests: list[ProcessedRequest] = []
        # Requests a concurrent `add_batch_of_requests` call is already sending. We await its outcome instead of
        # re-sending them, as (request, that call's in-flight future) pairs.
        awaited_in_flight: list[tuple[Request, asyncio.Future[bool]]] = []

        for request in pending_requests:
            request_id = unique_key_to_request_id(request.unique_key)
            if self._requests_cache.get(request_id):
                # We are not sure if it was already handled at this point, and it is not worth calling API for it.
                # It could have been handled by another client in the meantime, so cached information about
                # `request.was_already_handled` is not reliable.
                already_present_requests.append(
                    ProcessedRequest(
                        id=request_id,
                        unique_key=request.unique_key,
                        was_already_present=True,
                        was_already_handled=request.was_already_handled,
                    )
                )

            elif request_id in self._requests_being_added:
                # A concurrent call is already adding this request; await its outcome rather than re-sending it.
                awaited_in_flight.append((request, self._requests_being_added[request_id]))

            else:
                # Register an in-flight marker so a concurrent call dedupes against it; caching is deferred
                # until the platform confirms the request was accepted (see below).
                new_requests.append(request)
                self._requests_being_added[request_id] = loop.create_future()

        attempt_failed = False
        committed_request_ids: set[str] = set()
        if new_requests:
            # Prepare requests for API by converting to the client model.
            api_requests = [
                RequestWithoutId.model_validate(request.model_dump(by_alias=True)) for request in new_requests
            ]

            try:
                # Send requests to API.
                batch_response = await self._api_client.batch_add_requests(
                    requests=api_requests,
                    forefront=forefront,
                )

                batch_response_dict = batch_response.model_dump(by_alias=True)
                attempt_response = AddRequestsResponse.model_validate(batch_response_dict)

                # Commit only the requests the platform actually accepted to the local dedup cache. Caching after
                # the call succeeds (not before) keeps a failed call from poisoning the cache and silently
                # deduplicating a later retry of the same request.
                unprocessed_unique_keys = {request.unique_key for request in attempt_response.unprocessed_requests}
                processed_by_unique_key = {
                    request.unique_key: request for request in attempt_response.processed_requests
                }
                for request in new_requests:
                    if request.unique_key in unprocessed_unique_keys:
                        continue
                    request_id = unique_key_to_request_id(request.unique_key)
                    processed = processed_by_unique_key.get(request.unique_key)
                    was_already_handled_on_platform = processed is not None and processed.was_already_handled
                    self._cache_request(
                        request_id,
                        ProcessedRequest(
                            id=request_id,
                            unique_key=request.unique_key,
                            was_already_present=True,
                            was_already_handled=request.was_already_handled or was_already_handled_on_platform,
                        ),
                    )
                    committed_request_ids.add(request_id)

                # Add the locally known already present processed requests based on the local cache.
                attempt_response.processed_requests.extend(already_present_requests)
            except Exception:
                if not has_committed or not all(r.unique_key in unprocessed_by_key for r in new_requests):
                    raise
                attempt_failed = True
                logger.exception(
                    'Failed to retry unprocessed requests after partial commit; returning remaining unprocessed.'
                )
                attempt_response = AddRequestsResponse(
                    unprocessed_requests=[unprocessed_by_key[request.unique_key] for request in new_requests],
                    processed_requests=already_present_requests,
                )
            finally:
                # Release the in-flight markers we registered. Committed requests tell concurrent callers the
                # request reached the platform; everything else (unprocessed, API error, cancellation) tells them
                # it did not, so they retry instead of reporting false success.
                for request in new_requests:
                    request_id = unique_key_to_request_id(request.unique_key)
                    settle_pending_addition(
                        self._requests_being_added, request_id, committed=request_id in committed_request_ids
                    )

        else:
            attempt_response = AddRequestsResponse(
                unprocessed_requests=[],
                processed_requests=already_present_requests,
            )

        # Only requests returned unprocessed by the platform API are retried; concurrent in-flight failures
        # folded in below are returned directly to the caller without triggering extra API calls.
        retryable_keys = {request.unique_key for request in attempt_response.unprocessed_requests}

        # Fold in requests a concurrent call was already adding.
        await resolve_awaited_in_flight(awaited_in_flight, attempt_response)

        unprocessed_keys = {request.unique_key for request in attempt_response.unprocessed_requests}
        processed_this_attempt = [
            processed
            for processed in attempt_response.processed_requests
            if processed.unique_key not in unprocessed_keys and processed.unique_key not in seen_processed_keys
        ]
        seen_processed_keys.update(processed.unique_key for processed in processed_this_attempt)

        logger.debug(
            'Tried to add new requests: %d, succeeded to add new requests: %d, skipped already present requests: %d',
            len(new_requests),
            sum(1 for processed in processed_this_attempt if not processed.was_already_present),
            len(already_present_requests),
        )

        # Update assumed total count for newly added requests.
        new_request_count = sum(
            1
            for processed in processed_this_attempt
            if not processed.was_already_present and not processed.was_already_handled
        )
        self.metadata.total_request_count += new_request_count
        self.metadata.pending_request_count += new_request_count

        return (
            processed_this_attempt,
            attempt_response.unprocessed_requests,
            retryable_keys,
            bool(committed_request_ids),
            attempt_failed,
        )

    async def get_request(self, unique_key: str) -> Request | None:
        """Specific implementation of this method for the RQ shared access mode."""
        return await self._get_request_by_id(unique_key_to_request_id(unique_key))

    async def fetch_next_request(self) -> Request | None:
        """Specific implementation of this method for the RQ shared access mode."""
        # Ensure the queue head has requests if available. Fetching the head with lock to prevent race conditions.
        async with self._fetch_lock:
            await self._ensure_head_is_non_empty()

            # Pick the next request this client can safely process: one it is not already processing, and whose
            # platform lock has not lapsed (an expired lock may have been taken over by another consumer).
            now = datetime.now(tz=UTC)
            next_request_id: str | None = None
            lock_expires_at: datetime | None = None
            while self._queue_head:
                candidate_id = self._queue_head.popleft()

                if candidate_id in self._requests_in_progress:
                    # Already handed to a consumer in this process; do not process it twice.
                    continue

                cached = self._requests_cache.get(candidate_id)
                if cached is not None and cached.lock_expires_at is not None and cached.lock_expires_at <= now:
                    logger.debug(
                        'Skipping a queued request whose lock has expired; it may have been taken over by another '
                        'client and will be re-fetched with a fresh lock if still available',
                        extra={'next_request_id': candidate_id},
                    )
                    continue

                # Reserve the request before releasing the fetch lock so a concurrent fetch cannot pick it too.
                self._requests_in_progress.add(candidate_id)
                next_request_id = candidate_id
                lock_expires_at = cached.lock_expires_at if cached is not None else None
                break

            # If queue head is empty after ensuring, there are no requests
            if next_request_id is None:
                return None

        # Make sure the consumer gets the request with a lock window long enough to process it.
        if not await self._ensure_lock_window(next_request_id, lock_expires_at=lock_expires_at, now=now):
            self._requests_in_progress.discard(next_request_id)
            return None

        request = await self._get_or_hydrate_request(next_request_id)

        # Handle potential inconsistency where request might not be in the main table yet
        if request is None:
            logger.debug(
                'Cannot find a request from the beginning of queue, will be retried later',
                extra={'next_request_id': next_request_id},
            )
            self._requests_in_progress.discard(next_request_id)
            # This client still holds the lock, so no head listing returns the request; requeue it locally.
            self._queue_head.append(next_request_id)
            return None

        # If the request was already handled, skip it
        if request.handled_at is not None:
            logger.debug(
                'Request fetched from the beginning of queue was already handled',
                extra={'next_request_id': next_request_id},
            )
            self._requests_in_progress.discard(next_request_id)
            return None

        # `_get_or_hydrate_request` may return a request from the queue-head cache, which is populated by
        # `list_and_lock_head` and only holds a partial request (no user data, no headers). Re-fetch it by ID to
        # guarantee the caller gets the full request object.
        request = await self._get_request_by_id(next_request_id)
        if request is None:
            logger.debug(
                'Request fetched from the beginning of queue was not found in the RQ',
                extra={'next_request_id': next_request_id},
            )
            self._requests_in_progress.discard(next_request_id)
            self._queue_head.append(next_request_id)
            return None

        return request

    async def mark_request_as_handled(self, request: Request) -> ProcessedRequest | None:
        """Specific implementation of this method for the RQ shared access mode."""
        request_id = unique_key_to_request_id(request.unique_key)
        # The consumer is done with this request; stop tracking it as in progress.
        self._requests_in_progress.discard(request_id)
        # Set the handled_at timestamp if not already set
        if request.handled_at is None:
            request.handled_at = datetime.now(tz=UTC)

        try:
            # Update the request in the API
            processed_request = await self._update_request(request)
            processed_request.id = request_id
            processed_request.unique_key = request.unique_key

            # Update assumed handled count if this wasn't already handled
            if not processed_request.was_already_handled:
                self.metadata.handled_request_count += 1
                self.metadata.pending_request_count -= 1

            # Cache the request as handled. The platform response's `was_already_handled` reports the state
            # before this update, so it must not be cached as the request's current state.
            self._cache_request(
                cache_key=request_id,
                processed_request=processed_request.model_copy(update={'was_already_handled': True}),
                hydrated_request=request,
            )
        except Exception:
            logger.exception('Error marking request %s as handled.', request.unique_key)
            return None
        else:
            return processed_request

    async def reclaim_request(
        self,
        request: Request,
        *,
        forefront: bool = False,
    ) -> ProcessedRequest | None:
        """Specific implementation of this method for the RQ shared access mode."""
        # Check if the request was marked as handled and clear it. When reclaiming,
        # we want to put the request back for processing.
        if request.was_already_handled:
            request.handled_at = None

        # Reclaim with lock to prevent race conditions that could lead to double processing of the same request.
        async with self._fetch_lock:
            request_id = unique_key_to_request_id(request.unique_key)
            # The consumer is giving the request back; stop tracking it as in progress so it can be handed out again.
            self._requests_in_progress.discard(request_id)
            try:
                # Update the request in the API.
                processed_request = await self._update_request(request, forefront=forefront)
                processed_request.unique_key = request.unique_key

                # The platform reports the request's state before this update via `was_already_handled`. If it was
                # handled, this update moved it from handled back to pending, so mirror that in the local metadata.
                if processed_request.was_already_handled:
                    self.metadata.handled_request_count -= 1
                    self.metadata.pending_request_count += 1

                # Cache the request as pending again. The platform response's `was_already_handled` reports the
                # state before this update, so it must not be cached as the request's current state.
                self._cache_request(
                    request_id,
                    processed_request.model_copy(update={'was_already_handled': False}),
                    hydrated_request=request,
                )

                # If we're adding to the forefront, we need to check for forefront requests
                # in the next list_head call
                if forefront:
                    self._should_check_for_forefront_requests = True

            except Exception:
                logger.exception('Error reclaiming request %s', request.unique_key)
                return None
            else:
                return processed_request

    async def is_empty(self) -> bool:
        """Specific implementation of this method for the RQ shared access mode."""
        # Check _list_head.
        # Without the lock the `is_empty` is prone to falsely report True with some low probability race condition.
        async with self._fetch_lock:
            return await self._is_empty()

    async def is_finished(self) -> bool:
        """Specific implementation of this method for the RQ shared access mode."""
        async with self._fetch_lock:
            # `_is_empty` has to be awaited first: listing the head is what refreshes `_queue_has_locked_requests`,
            # which stays `None` until then. A request this client is still processing keeps the queue unfinished even
            # when the head lists empty.
            if not await self._is_empty() or self._queue_has_locked_requests or self._requests_in_progress:
                return False

            # The head listing is eventually consistent: it can miss a just-added request (and report no locked
            # requests) for a short while, so an empty head alone is not proof the queue is finished. Confirm the
            # verdict against per-request reads before reporting `True`.
            return await self._all_known_requests_handled()

    async def _all_known_requests_handled(self) -> bool:
        """Confirm via the API that every request this client knows about was handled. Caller must hold the lock.

        Each locally known request not yet seen handled is re-read by ID, a signal independent of the head listing
        that missed it. The check is one-sided on purpose: only a request the platform reports as handled counts as
        done, so a by-ID read that lags behind can delay the finished verdict but never produce it too early.
        Confirmed requests stop being tracked as unhandled, so each one is verified at most once: a client that
        handled its own requests has nothing left to check, and one waiting on a straggler only re-fetches that
        straggler.
        """
        if self._requests_being_added:
            # An in-flight `add_batch_of_requests` call is about to commit new requests.
            return False

        unhandled = list(self._unhandled_request_ids)
        for start in range(0, len(unhandled), self._VERIFICATION_BATCH_SIZE):
            if not await self._confirm_requests_handled(unhandled[start : start + self._VERIFICATION_BATCH_SIZE]):
                return False

        return True

    async def _confirm_requests_handled(self, request_ids: Sequence[str]) -> bool:
        """Fetch the given requests in parallel and report whether the platform has all of them handled.

        Requests the platform confirms as handled are dropped from `_unhandled_request_ids` even when another
        request in the same batch reports the queue as unfinished, so no confirmation is fetched twice.
        """
        requests = await asyncio.gather(*(self._get_request_by_id(request_id) for request_id in request_ids))

        all_handled = True
        for request_id, request in zip(request_ids, requests, strict=True):
            # A request that is missing (not yet propagated) or unhandled (pending, or locked by another client)
            # means the queue is not finished.
            if request is None or request.handled_at is None:
                all_handled = False
                continue

            self._unhandled_request_ids.discard(request_id)
            if cached_request := self._requests_cache.get(request_id):
                cached_request.was_already_handled = True

        return all_handled

    async def _is_empty(self) -> bool:
        """Check whether anything is available to fetch. Lock-free core of `is_empty`, caller must hold the lock."""
        head = await self._list_head(limit=1)
        # The cached head lists only hydrated requests, but `fetch_next_request` also hydrates an evicted ID on demand.
        return len(head.items) == 0 and not self._queue_head

    async def _get_metadata_estimate(self) -> RequestQueueMetadata:
        """Try to get cached metadata first. If multiple clients, fuse with global metadata.

        This method is used internally to avoid unnecessary API call unless needed (multiple clients).
        Local estimation of metadata is without delay, unlike metadata from API. In situation where there is only one
        client, it is the better choice.
        """
        if self.metadata.had_multiple_clients:
            return await self._metadata_getter()

        # Get local estimation (will not include changes done bo another client)
        return self.metadata

    async def _get_request_by_id(self, request_id: str) -> Request | None:
        response = await self._api_client.get_request(request_id)

        if response is None:
            return None

        return to_crawlee_request(response)

    async def _ensure_head_is_non_empty(self) -> None:
        """Ensure that the queue head has requests if they are available in the queue."""
        # If queue head has adequate requests, skip fetching more
        if len(self._queue_head) > 1 and not self._should_check_for_forefront_requests:
            return

        # Fetch requests from the API and populate the queue head
        await self._list_head()

    async def _ensure_lock_window(
        self,
        request_id: str,
        *,
        lock_expires_at: datetime | None,
        now: datetime,
    ) -> bool:
        """Ensure a request about to be handed to a consumer stays locked long enough to be processed.

        A request whose lock still has at least `_MIN_LOCK_TIME_AT_HANDOFF` left is handed out as it is - the batch
        lock acquired when the head was listed already covers the consumer, and prolonging it would only cost an
        extra API write. Anything below that (or an unknown expiry) is prolonged, so the consumer gets a full lock
        window starting at hand-off.

        Args:
            request_id: ID of the request about to be handed to a consumer.
            lock_expires_at: When the currently held lock on the request expires, if known.
            now: The current time, as observed when the request was picked from the queue head.

        Returns:
            Whether the request is locked for long enough to be handed to a consumer.
        """
        if lock_expires_at is not None and lock_expires_at - now >= self._MIN_LOCK_TIME_AT_HANDOFF:
            return True

        try:
            lock_info = await self._api_client.prolong_request_lock(
                request_id,
                lock_duration=self._DEFAULT_LOCK_TIME,
            )
        except Exception as exc:
            logger.debug('Failed to prolong the lock of request %s, skipping it: %s', request_id, exc)
            return False

        # `None` means the lock was not (re)acquired; skip the request rather than process it without a lock.
        if lock_info is None:
            logger.debug('Lock of request %s could not be re-acquired, skipping it', request_id)
            return False

        if (cached := self._requests_cache.get(request_id)) is not None:
            cached.lock_expires_at = lock_info.lock_expires_at

        return True

    async def _get_or_hydrate_request(self, request_id: str) -> Request | None:
        """Get a request by ID, either from cache or by fetching from API.

        Args:
            request_id: ID of the request to get.

        Returns:
            The request if found and valid, otherwise None.
        """
        # First check if the request is in our cache
        cached_entry = self._requests_cache.get(request_id)

        if cached_entry and cached_entry.hydrated:
            # If we have the request hydrated in cache, return it
            return cached_entry.hydrated

        # If not in cache or not hydrated, fetch the request
        try:
            # Fetch the request data
            request = await self._get_request_by_id(request_id)

            # If request is not found and return None
            if not request:
                return None

            # Cache the hydrated request, preserving any known lock expiry for `fetch_next_request`'s liveness check.
            self._cache_request(
                cache_key=request_id,
                processed_request=ProcessedRequest(
                    id=request_id,
                    unique_key=request.unique_key,
                    was_already_present=True,
                    was_already_handled=request.handled_at is not None,
                ),
                hydrated_request=request,
                lock_expires_at=cached_entry.lock_expires_at if cached_entry else None,
            )
        except Exception as exc:
            logger.debug('Error fetching request %s: %s', request_id, exc)
            return None
        else:
            return request

    async def _update_request(
        self,
        request: Request,
        *,
        forefront: bool = False,
    ) -> ProcessedRequest:
        """Update a request in the queue.

        Args:
            request: The updated request.
            forefront: Whether to put the updated request in the beginning or the end of the queue.

        Returns:
            The updated request
        """
        api_request = RequestResource.model_validate(
            {**request.model_dump(by_alias=True), 'id': unique_key_to_request_id(request.unique_key)}
        )
        response = await self._api_client.update_request(
            request=api_request,
            forefront=forefront,
        )

        return ProcessedRequest.model_validate(
            {'uniqueKey': request.unique_key} | response.model_dump(by_alias=True),
        )

    async def _list_head(
        self,
        *,
        limit: int = 25,
    ) -> RequestQueueHead:
        """Retrieve requests from the beginning of the queue.

        Args:
            limit: Maximum number of requests to retrieve.

        Returns:
            A collection of requests from the beginning of the queue.
        """
        # Return from cache if available and we're not checking for new forefront requests
        if self._queue_head and not self._should_check_for_forefront_requests:
            logger.debug('Using cached queue head with %d requests', len(self._queue_head))
            # Create a list of requests from the cached queue head
            items = []
            for request_id in list(self._queue_head)[:limit]:
                cached_request = self._requests_cache.get(request_id)
                if cached_request and cached_request.hydrated:
                    items.append(cached_request.hydrated)

            metadata = await self._get_metadata_estimate()

            return RequestQueueHead(
                limit=limit,
                had_multiple_clients=metadata.had_multiple_clients,
                queue_modified_at=metadata.modified_at,
                items=items,
                lock_time=None,
                queue_has_locked_requests=self._queue_has_locked_requests,
            )
        leftover_buffer = list[str]()
        if self._should_check_for_forefront_requests:
            leftover_buffer = list(self._queue_head)
            self._queue_head.clear()
            self._should_check_for_forefront_requests = False

        # Otherwise fetch from API
        locked_queue_head = await self._api_client.list_and_lock_head(
            lock_duration=self._DEFAULT_LOCK_TIME,
            limit=limit,
        )

        # Update the queue head cache
        self._queue_has_locked_requests = locked_queue_head.queue_has_locked_requests
        # Check if there is another client working with the RequestQueue
        self.metadata.had_multiple_clients = locked_queue_head.had_multiple_clients

        for request_data in locked_queue_head.items:
            request = to_crawlee_request(request_data)
            request_id = request_data.id

            # Skip requests without ID or unique key
            if not request.unique_key or not request_id:
                logger.debug(
                    'Skipping request from queue head, missing unique key or id',
                    extra={
                        'unique_key': request.unique_key,
                        'id': request_id,
                    },
                )
                continue

            # Skip requests this client is already processing (e.g. re-listed after their lock lapsed). Re-adding
            # them would hand the same request to a second consumer in this process.
            if request_id in self._requests_in_progress:
                continue

            # Cache the request together with its lock expiry, so `fetch_next_request` can tell whether the lock is
            # still held before handing the request to a consumer.
            self._cache_request(
                request_id,
                ProcessedRequest(
                    id=request_id,
                    unique_key=request.unique_key,
                    was_already_present=True,
                    was_already_handled=False,
                ),
                hydrated_request=request,
                lock_expires_at=request_data.lock_expires_at,
            )
            self._queue_head.append(request_id)

        for leftover_id in leftover_buffer:
            # After adding new requests to the forefront, any existing leftover locked request is kept in the end.
            self._queue_head.append(leftover_id)

        return RequestQueueHead.from_client_locked_head(locked_queue_head)

    def _cache_request(
        self,
        cache_key: str,
        processed_request: ProcessedRequest,
        *,
        hydrated_request: Request | None = None,
        lock_expires_at: datetime | None = None,
    ) -> None:
        """Cache a request for future use.

        Args:
            cache_key: The key to use for caching the request. It should be request ID.
            processed_request: The processed request information.
            hydrated_request: The hydrated request object, if available.
            lock_expires_at: When the platform lock on the request expires, if it is currently locked by this client.
        """
        if processed_request.id is None:
            raise ValueError('ProcessedRequest must have an ID to be cached.')

        self._requests_cache[cache_key] = CachedRequest(
            id=processed_request.id,
            was_already_handled=processed_request.was_already_handled,
            hydrated=hydrated_request,
            lock_expires_at=lock_expires_at,
        )

        if processed_request.was_already_handled:
            self._unhandled_request_ids.discard(cache_key)
        else:
            self._unhandled_request_ids.add(cache_key)
