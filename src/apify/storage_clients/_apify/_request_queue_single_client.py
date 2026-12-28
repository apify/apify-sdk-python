from __future__ import annotations

import asyncio
from collections import deque
from datetime import UTC, datetime
from logging import getLogger
from typing import TYPE_CHECKING, Final

from cachetools import LRUCache

from apify_client._models import RequestResource, RequestWithoutId
from crawlee.storage_clients.models import AddRequestsResponse, ProcessedRequest, RequestQueueMetadata

from ._utils import (
    MAX_UNPROCESSED_REQUESTS_RETRIES,
    UNPROCESSED_REQUESTS_RETRY_DELAY_SECS,
    resolve_awaited_in_flight,
    settle_pending_addition,
    to_crawlee_request,
    unique_key_to_request_id,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from apify_client._resource_clients import RequestQueueClientAsync
    from crawlee.storage_clients.models import UnprocessedRequest

    from apify import Request

logger = getLogger(__name__)


class ApifyRequestQueueSingleClient:
    """Internal request queue client implementation for single-consumer scenarios on the Apify platform.

    This implementation minimizes API calls and resource usage by leveraging local caching and head estimation.
    It is designed for scenarios where only one client consumes requests from the queue at a time, though multiple
    producers may add requests concurrently.

    ### Usage constraints

    This client must operate within the following constraints to function correctly:

    - **Single consumer**: Only one client should be consuming (fetching) requests from the queue at any given time.
    - **Multiple producers allowed**: Multiple clients can add requests concurrently, but their forefront requests
      may not be prioritized immediately since this client relies on local head estimation.
    - **Append-only queue**: Requests should only be added to the queue, never deleted by other clients.
      Marking requests as handled is permitted.
    - **No external modifications**: Other producers can add new requests but should not modify existing ones,
      as modifications won't be reflected in the local cache.

    If these constraints are not met, the client may exhibit unpredictable behavior.

    This class is used internally by `ApifyRequestQueueClient` when `access='single'` is specified.

    Public methods are not individually documented as they implement the interface defined in `RequestQueueClient`.
    """

    _MAX_HEAD_ITEMS: Final[int] = 1000
    """The maximum head items read count limited by API."""

    def __init__(
        self,
        *,
        api_client: RequestQueueClientAsync,
        metadata: RequestQueueMetadata,
        cache_size: int,
    ) -> None:
        """Initialize a new single-consumer request queue client instance.

        Use `ApifyRequestQueueClient.open(access='single')` instead of calling this directly.

        Args:
            api_client: The Apify API client for request queue operations.
            metadata: Initial metadata for the request queue.
            cache_size: Maximum number of requests to cache locally.
        """
        self.metadata = metadata
        """Current metadata for the request queue."""

        self._api_client = api_client
        """The Apify API client for communication with Apify platform."""

        self._requests_cache: LRUCache[str, Request] = LRUCache(maxsize=cache_size)
        """LRU cache storing unhandled request objects, keyed by request ID."""

        self._head_requests: deque[str] = deque()
        """Ordered queue of request IDs representing the local estimate of the queue head.

        Served from the right end, so `append` places a request at the top of the head and `appendleft` at the bottom.
        """

        self._requests_already_handled: set[str] = set()
        """Set of request IDs known to be already processed on the platform.

        Used for efficient local deduplication without needing to cache full request objects.
        """

        self._requests_in_progress: set[str] = set()
        """Set of request IDs currently being processed by this client.

        Tracked locally to accurately determine when the queue is empty for this single consumer.
        """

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

        self._initialized_caches = False
        """Flag indicating whether local caches have been populated from existing queue contents.

        Initialization is performed lazily when deduplication is first needed (during add_batch_of_requests).
        """

    async def add_batch_of_requests(
        self,
        requests: Sequence[Request],
        *,
        forefront: bool = False,
    ) -> AddRequestsResponse:
        """Specific implementation of this method for the RQ single access mode."""
        if not self._initialized_caches:
            # One time process to initialize local caches for existing request queues.
            await self._init_caches()
            self._initialized_caches = True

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
        new_requests: list[Request] = []
        already_present_requests: list[ProcessedRequest] = []
        # Requests a concurrent `add_batch_of_requests` call is already sending. We await its outcome instead of
        # re-sending them, as (request, that call's in-flight future) pairs.
        awaited_in_flight: list[tuple[Request, asyncio.Future[bool]]] = []

        for request in pending_requests:
            # Calculate id for request
            request_id = unique_key_to_request_id(request.unique_key)

            # Check if request is known to be already handled (it has to be present as well.)
            if request_id in self._requests_already_handled:
                already_present_requests.append(
                    ProcessedRequest(
                        id=request_id,
                        unique_key=request.unique_key,
                        was_already_present=True,
                        was_already_handled=True,
                    )
                )
            # Check if request is known to be already present, but unhandled
            elif self._requests_cache.get(request_id):
                already_present_requests.append(
                    ProcessedRequest(
                        id=request_id,
                        unique_key=request.unique_key,
                        was_already_present=True,
                        was_already_handled=request.was_already_handled,
                    )
                )
            # Check if a concurrent call is already adding this request, and await its outcome rather than
            # re-sending it.
            elif request_id in self._requests_being_added:
                awaited_in_flight.append((request, self._requests_being_added[request_id]))
            else:
                # Push the request to the platform. Probably not there, or we are not aware of it. Register an
                # in-flight marker so a concurrent call dedupes against it; caching is deferred until the
                # platform confirms the request was accepted (see below).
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
                batch_response = await self._api_client.batch_add_requests(requests=api_requests, forefront=forefront)
                batch_response_dict = batch_response.model_dump(by_alias=True)
                attempt_response = AddRequestsResponse.model_validate(batch_response_dict)

                # Commit only the requests the platform actually accepted to the local caches. Caching after the
                # call succeeds (not before) keeps a failed call from poisoning the cache and silently
                # deduplicating a later retry of the same request.
                unprocessed_unique_keys = {request.unique_key for request in attempt_response.unprocessed_requests}
                processed_by_unique_key = {
                    request.unique_key: request for request in attempt_response.processed_requests
                }
                for request in new_requests:
                    if request.unique_key in unprocessed_unique_keys:
                        continue
                    request_id = unique_key_to_request_id(request.unique_key)
                    committed_request_ids.add(request_id)
                    # A request handled on the platform (e.g. by an earlier client of this RQ) stays out of the
                    # cache and the head, so it is never fetched again.
                    processed = processed_by_unique_key.get(request.unique_key)
                    if processed is not None and processed.was_already_handled:
                        self._requests_already_handled.add(request_id)
                        continue
                    self._requests_cache[request_id] = request
                    if forefront:
                        self._head_requests.append(request_id)
                    else:
                        self._head_requests.appendleft(request_id)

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
        """Specific implementation of this method for the RQ single access mode."""
        return await self._get_request_by_id(id=unique_key_to_request_id(unique_key))

    async def fetch_next_request(self) -> Request | None:
        """Specific implementation of this method for the RQ single access mode."""
        await self._ensure_head_is_non_empty()

        while self._head_requests:
            request_id = self._head_requests.pop()
            if request_id not in self._requests_in_progress and request_id not in self._requests_already_handled:
                self._requests_in_progress.add(request_id)
                request = await self._get_request_by_id(request_id)
                if request is None:
                    # Defensive guard against an unexpected `None` from the platform: leaving the id in
                    # `_requests_in_progress` would make `is_empty()` never settle and filter the id out of future
                    # head reconciliations, with no recovery path for the caller.
                    self._requests_in_progress.discard(request_id)
                    continue
                return request
        # No request locally and the ones returned from the platform are already in progress.
        return None

    async def mark_request_as_handled(self, request: Request) -> ProcessedRequest | None:
        """Specific implementation of this method for the RQ single access mode."""
        # Set the handled_at timestamp if not already set
        request_id = unique_key_to_request_id(request.unique_key)

        if cached_request := self._requests_cache.get(request_id):
            cached_request.handled_at = request.handled_at

        if request.handled_at is None:
            request.handled_at = datetime.now(tz=UTC)
            self.metadata.handled_request_count += 1
            self.metadata.pending_request_count -= 1

        try:
            # Remember that we handled this request, to optimize local deduplication.
            self._requests_already_handled.add(request_id)
            self._requests_in_progress.discard(request_id)
            # Remove request from cache, it will most likely not be needed.
            self._requests_cache.pop(request_id, None)
            # Update the request in the API
            # Works as upsert - adds the request if it does not exist yet. (Local request that was handled before
            # adding to the queue.)
            processed_request = await self._update_request(request)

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
        """Specific implementation of this method for the RQ single access mode."""
        # Check if the request was marked as handled and clear it. When reclaiming,
        # we want to put the request back for processing.

        request_id = unique_key_to_request_id(request.unique_key)

        if request.was_already_handled:
            request.handled_at = None

        try:
            # Make sure request is in the local cache. We might need it.
            self._requests_cache[request_id] = request

            # No longer in progress
            self._requests_in_progress.discard(request_id)
            # No longer handled
            self._requests_already_handled.discard(request_id)

            # `is_empty` reads only the head estimation, so the reclaimed request has to go back into it until the
            # platform head listing catches up. Placement mirrors `add_batch_of_requests`.
            if forefront:
                self._head_requests.append(request_id)
            else:
                self._head_requests.appendleft(request_id)

            processed_request = await self._update_request(request, forefront=forefront)
            processed_request.id = request_id
            processed_request.unique_key = request.unique_key
            # The platform reports the request's state before this update via `was_already_handled`. If it was
            # handled, this update moved it from handled back to pending, so mirror that in the local metadata.
            if processed_request.was_already_handled:
                self.metadata.handled_request_count -= 1
                self.metadata.pending_request_count += 1

        except Exception:
            logger.exception('Error reclaiming request %s', request.unique_key)
            return None
        else:
            return processed_request

    async def is_empty(self) -> bool:
        """Specific implementation of this method for the RQ single access mode."""
        await self._ensure_head_is_non_empty()
        return not self._head_requests

    async def is_finished(self) -> bool:
        """Specific implementation of this method for the RQ single access mode."""
        return await self.is_empty() and not self._requests_in_progress

    async def _ensure_head_is_non_empty(self) -> None:
        """Ensure that the queue head has requests if they are available in the queue."""
        if len(self._head_requests) <= 1:
            await self._list_head()

    async def _list_head(self) -> None:
        desired_new_head_items = 200
        # The head will contain in progress requests as well, so we need to fetch more, to get some new ones.
        requested_head_items = min(self._MAX_HEAD_ITEMS, desired_new_head_items + len(self._requests_in_progress))
        response = await self._api_client.list_head(limit=requested_head_items)

        # Update metadata
        # Check if there is another client working with the RequestQueue
        self.metadata.had_multiple_clients = response.had_multiple_clients
        # Should warn once? This might be outside expected context if the other consumers consumes at the same time

        if response.queue_modified_at:
            self.metadata.modified_at = max(self.metadata.modified_at, response.queue_modified_at)

        # Update the cached data
        for request_data in response.items:
            request = to_crawlee_request(request_data)
            request_id = request_data.id

            if request_id in self._requests_in_progress:
                # Ignore requests that are already in progress, we will not process them again.
                continue

            if request_id in self._requests_already_handled:
                # Request is locally known to be handled, but platform is not aware of it.
                # This can be either due to delay in API data propagation or failed API call to mark it as handled.
                continue

            if request.was_already_handled:
                # Do not cache fully handled requests, we do not need them. Just cache their id.
                self._requests_already_handled.add(request_id)
            # Add new requests to the end of the head, unless already present in head
            elif request_id not in self._head_requests:
                self._head_requests.appendleft(request_id)

    async def _get_request_by_id(self, id: str) -> Request | None:
        """Get a request by id.

        Args:
            id: Id of request to get.

        Returns:
            The request or None if not found.
        """
        if id in self._requests_cache:
            return self._requests_cache[id]

        # Requests that were not added by this client are not in local cache. Fetch them from platform.
        response = await self._api_client.get_request(id)

        if response is None:
            return None

        request = to_crawlee_request(response)

        # Updated local caches
        if id in self._requests_in_progress:
            # No caching of requests that are already in progress, client is already aware of them.
            pass
        elif request.was_already_handled:
            # Cache only id for already handled requests
            self._requests_already_handled.add(id)
        else:
            # Cache full request for unhandled requests that are not yet in progress and are not yet handled.
            self._requests_cache[id] = request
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

    async def _init_caches(self) -> None:
        """Initialize the local caches by getting requests from the existing queue.

        This is mainly done to improve local deduplication capability. List request can return up to 10k requests, but
        their order is implementation detail and does not respect head order or insertion order.

        Deduplication on platform is expensive, it takes 1 API call per request and 1 write operation per request.
        Local deduplication is cheaper, it takes 1 API call for whole cache and 1 read operation per request.
        """
        response = await self._api_client.list_requests(limit=10_000)
        for request_data in response.items:
            request_id = request_data.id
            if request_id is None:
                continue

            request = to_crawlee_request(request_data)

            if request.was_already_handled:
                # Cache just id for deduplication
                self._requests_already_handled.add(request_id)
            else:
                # Cache full request
                self._requests_cache[request_id] = request
