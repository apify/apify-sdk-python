from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import math
import re
from datetime import datetime, timedelta
from logging import getLogger
from typing import TYPE_CHECKING, Any, Literal
from weakref import WeakValueDictionary

from pydantic import BaseModel, ConfigDict, Field, SerializerFunctionWrapHandler, ValidationError, model_serializer
from pydantic.alias_generators import to_camel

from apify_client._resource_clients import RunClientAsync
from apify_client.errors import ApifyApiError, ForbiddenError, NotFoundError, UnauthorizedError
from apify_client.http_clients import StreamedRequestBody

from apify._utils import docs_group

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable

    from apify_client import ApifyClientAsync
    from apify_client._literals import ActorPermissionLevel
    from apify_client._models import Run, WebhookRepresentation

    from apify.storages import KeyValueStore

logger = getLogger(__name__)

CHILD_RUNS_KEY = 'APIFY_ACTOR_CHILD_RUNS'
"""Key of the record in the default key-value store that holds the child run registry."""

_ABORTED_STATUSES = frozenset({'ABORTING', 'ABORTED'})

TERMINAL_RUN_STATUSES = frozenset({'SUCCEEDED', 'FAILED', 'ABORTED', 'TIMED-OUT'})
"""Statuses of a run that is finished. A run in any other status is active."""

ABORT_WITH_PARENT_TIMEOUT_SECS = 10
"""How long aborting the child runs with the parent is waited for."""

STARTS_IN_FLIGHT_TIMEOUT_SECS = 10
"""How long a reboot, metamorph or exit of the parent waits for the start requests that are already sent."""

STATUS_MAX_AGE_SECS = 10
"""How long an observed active status counts toward the concurrency limit before the run is fetched again."""

_RESOURCE_LIMIT_ERROR_TYPES = frozenset({'actor-memory-limit-exceeded', 'concurrent-runs-limit-exceeded'})
"""Error types the API rejects a run start with while the account lacks the memory or a run slot for it."""

WAIT_FOR_RESOURCES_COOLDOWN_SECS = 10
"""Time between two attempts to start a run that the API rejected for lack of account resources."""

_NOT_FOUND_GRACE_SECS = 3
"""How long a recorded run that the API reports as missing is looked up again before it counts as gone."""

_NOT_FOUND_RETRY_INTERVAL_SECS = 0.25

EXCESSIVE_CHILD_RUNS_THRESHOLD = 50
"""Number of records above which the registry logs a warning about its size, once per process."""

RUN_NAME_MAX_LENGTH = 63
"""Maximum length of a run name, explicit or implicit. It matches the limit for storage names."""

RUN_NAME_PATTERN = re.compile(rf'[a-zA-Z0-9_-]{{1,{RUN_NAME_MAX_LENGTH}}}')
"""Format of a run name, explicit or implicit: characters and a length that the platform can use as a key if it stores
run names."""


def resendable_run_input(run_input: Any, *, wait_for_resources: bool | timedelta) -> tuple[Any, bool | timedelta]:
    """Return the input to send at every attempt to start a run, and the `wait_for_resources` to start it with.

    A streamed input is wrapped once in a `StreamedRequestBody`, which the client rewinds before each attempt. A source
    that cannot be rewound, such as a generator, is used up by the first attempt, so its start is not retried.
    """
    if wait_for_resources is False or not StreamedRequestBody.is_streamable(run_input):
        return run_input, wait_for_resources
    body = run_input if isinstance(run_input, StreamedRequestBody) else StreamedRequestBody(run_input)
    return body, wait_for_resources if body.rewindable else False


async def start_untracked_run(start_run: Callable[[], Awaitable[Run]], *, wait_for_resources: bool | timedelta) -> Run:
    """Start a run that is not recorded, retrying the start while the account lacks the resources for the run.

    The start is retried as in `ChildRunRegistry.find_or_start`, and `start_run` is called again for each attempt.
    """
    deadline: float | None = None
    while True:
        try:
            return await start_run()
        except ApifyApiError as exc:
            if not _is_resource_rejection(exc, wait_for_resources=wait_for_resources):
                raise
            if deadline is None:
                deadline = _retry_deadline(wait_for_resources=wait_for_resources)
            delay = _retry_delay(exc, deadline)
            logger.info('Not enough resources to start a child run, retrying in %.3g s: %s', delay, exc.message)
        await asyncio.sleep(delay)


def _is_resource_rejection(exc: ApifyApiError, *, wait_for_resources: bool | timedelta) -> bool:
    """Return whether `exc` rejected a start for lack of account resources, and the start is to be retried."""
    return wait_for_resources is not False and exc.type in _RESOURCE_LIMIT_ERROR_TYPES


def _retry_deadline(*, wait_for_resources: bool | timedelta) -> float:
    """Return the event loop time at which a start rejected just now for lack of account resources stops retrying."""
    if isinstance(wait_for_resources, timedelta):
        return asyncio.get_running_loop().time() + wait_for_resources.total_seconds()
    return math.inf


def _retry_delay(exc: ApifyApiError, deadline: float) -> float:
    """Return the seconds before the next attempt to start a run that `exc` rejected, or raise `exc` past `deadline`."""
    remaining = deadline - asyncio.get_running_loop().time()
    if remaining <= 0:
        raise exc
    return min(WAIT_FOR_RESOURCES_COOLDOWN_SECS, remaining)


def run_key(run_id: str) -> str:
    """Return the registry key of a child run started without an explicit or implicit run name."""
    return f'run:{run_id}'


def name_key(run_name: str) -> str:
    """Return the registry key of a child run started with `run_name`."""
    return f'name:{run_name}'


def run_name_from_key(key: str) -> str | None:
    """Return the run name in a registry key, or `None` for a key of another kind."""
    kind, _, value = key.partition(':')
    return value if kind == 'name' else None


def implicit_key(checksum: str) -> str:
    """Return the registry key of a child run whose implicit run name is derived from the checksum of its request.

    The implicit run name is the first `RUN_NAME_MAX_LENGTH` characters of the 64-character checksum, so it matches
    `RUN_NAME_PATTERN` like an explicit one.
    """
    return f'implicit:{checksum[:RUN_NAME_MAX_LENGTH]}'


class ChildRunRecord(BaseModel):
    """A child run as recorded in the child run registry of this Actor run.

    Fields this SDK version does not know, e.g. written by a newer SDK before a metamorph, are kept.
    """

    model_config = ConfigDict(populate_by_name=True, alias_generator=to_camel, frozen=True, extra='allow')

    run_id: str
    """ID of the run."""

    status: str
    """Last status of the run observed by this Actor run. It can be out of date."""

    abort_with_parent: bool
    """Whether the run is aborted when this Actor run is gracefully aborted."""

    checksum: str | None = None
    """SHA-256 of the request a run with an explicit or implicit run name was started with, `None` for any other run."""

    last_redirected_log_at: datetime | None = None
    """Timestamp of the last message of the run's log that this Actor run redirected to its own log, `None` if it
    redirected none."""

    log_redirect_finished_at: datetime | None = None
    """The `finishedAt` of the run at the time this Actor run redirected its log up to its end, `None` if it has not.
    A run that is resurrected finishes again at a later time, and its log is no longer redirected up to its end."""

    @model_serializer(mode='wrap')
    def _serialize(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        # Only the missing known optional fields are left out. Unknown fields are kept as they are, also when they
        # are null. The registry is stored under the camelCase names it shares with the other SDKs.
        data = handler(self)
        if self.checksum is None:
            del data['checksum']
        if self.last_redirected_log_at is None:
            data.pop('lastRedirectedLogAt', None)
        if self.log_redirect_finished_at is None:
            data.pop('logRedirectFinishedAt', None)
        return data


@docs_group('Actor')
class ChildRunClient(RunClientAsync):
    """Client for a child run of this Actor run, as returned by `Actor.child_runs()`."""

    def __init__(self, run_client: RunClientAsync, *, run_name: str | None, abort_with_parent: bool) -> None:
        """Create the client from a client for the same run, with the settings of the API client that made it.

        Args:
            run_client: Client for the run, e.g. from `ApifyClientAsync.run()`.
            run_name: The run name of the call that recorded the run, or `None` for a run started without one.
            abort_with_parent: Whether the run is aborted together with this Actor run.
        """
        # The state of a resource client comes from the private settings of the API client, so it is copied.
        vars(self).update(vars(run_client))
        self._run_name = run_name
        self._abort_with_parent = abort_with_parent

    @property
    def run_name(self) -> str | None:
        """The run name of the call that recorded the run, or `None` for a run started without one."""
        return self._run_name

    @property
    def abort_with_parent(self) -> bool:
        """Whether the run is aborted together with this Actor run.

        The value is a snapshot from the time of the `Actor.child_runs()` call that returned this client.
        """
        return self._abort_with_parent


class _StoredRegistry(BaseModel):
    """The child run registry as stored in a key-value store.

    Top-level members this SDK version does not know are kept.
    """

    model_config = ConfigDict(extra='allow')

    runs: dict[str, ChildRunRecord] = Field(default_factory=dict)


async def _open_default_key_value_store() -> KeyValueStore:
    # The Actor module imports this one.
    from apify import Actor  # noqa: PLC0415

    return await Actor.open_key_value_store()


def _canonical_number(value: float) -> str:
    """Serialize a finite float the way `Number.prototype.toString` of ECMAScript does, as RFC 8785 requires."""
    if value == 0:
        return '0'

    sign = '-' if value < 0 else ''
    mantissa, _, exponent = repr(abs(value)).partition('e')
    integer_part, _, fraction_part = mantissa.partition('.')

    # The value equals `0.<digits> * 10 ** point`.
    all_digits = integer_part + fraction_part
    significant_digits = all_digits.lstrip('0')
    point = len(integer_part) + int(exponent or 0) - (len(all_digits) - len(significant_digits))
    digits = significant_digits.rstrip('0')
    digit_count = len(digits)

    if digit_count <= point <= 21:  # noqa: PLR2004
        return f'{sign}{digits}{"0" * (point - digit_count)}'
    if 0 < point <= 21:  # noqa: PLR2004
        return f'{sign}{digits[:point]}.{digits[point:]}'
    if -6 < point <= 0:  # noqa: PLR2004
        return f'{sign}0.{"0" * -point}{digits}'

    exponent_sign = '+' if point > 0 else '-'
    fraction = f'.{digits[1:]}' if digit_count > 1 else ''
    return f'{sign}{digits[0]}{fraction}e{exponent_sign}{abs(point - 1)}'


def _canonical_json(value: Any) -> str:
    """Serialize a JSON value as canonical JSON (RFC 8785, JCS).

    An integer too large for an IEEE 754 double is written with all its digits, since that is what the client sends.
    """
    if value is None:
        return 'null'
    if value is True:
        return 'true'
    if value is False:
        return 'false'
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return _canonical_number(value)
    if isinstance(value, (list, tuple)):
        items = ','.join(_canonical_json(item) for item in value)
        return f'[{items}]'
    if isinstance(value, dict):
        # RFC 8785 sorts the keys by their UTF-16 code units.
        sorted_keys = sorted(value, key=lambda key: key.encode('utf-16-be', 'surrogatepass'))
        members = [f'{json.dumps(key, ensure_ascii=False)}:{_canonical_json(value[key])}' for key in sorted_keys]
        return f'{{{",".join(members)}}}'
    raise TypeError(f'Cannot serialize a {type(value).__name__} value as canonical JSON.')


def _to_json_input(run_input: Any, content_type: str | None) -> Any:
    """Convert the input of a run to the JSON document the client sends to the API.

    Raises:
        TypeError: If the client would not send the input as JSON.
    """
    if content_type and 'application/json' not in content_type.lower():
        raise TypeError(f'the content type of the input is {content_type!r}')
    if StreamedRequestBody.is_streamable(run_input):
        raise TypeError(f'the input is a {type(run_input).__name__}')
    if isinstance(run_input, (str, bytes, bytearray)):
        # The client sends a string or bytes input as it is, so it is JSON only under a JSON content type.
        if not content_type:
            raise TypeError(f'the input is a {type(run_input).__name__}')
        try:
            return json.loads(run_input)
        except ValueError as exc:
            raise TypeError(f'the input is not valid JSON ({exc})') from exc
    serialized = json.dumps(run_input, ensure_ascii=False, allow_nan=False, default=str)
    return json.loads(serialized)


def checksum_run_options(
    *,
    build: str | None = None,
    force_permission_level: ActorPermissionLevel | None = None,
    webhooks: list[WebhookRepresentation] | None = None,
) -> dict[str, Any]:
    """Return the run options that enter the checksum and are set, under the names and with the values of the API.

    Only the options that change which code runs, or what it is allowed to do, enter the checksum. The others, such
    as the memory limit or the timeout, can differ between processes of this Actor run.

    Args:
        build: The Actor build to run.
        force_permission_level: Permission level of the run.
        webhooks: Ad-hoc webhooks of the run.
    """
    webhook_dicts = [webhook.model_dump(mode='json', by_alias=True, exclude_none=True) for webhook in webhooks or []]
    options = {
        'build': build,
        'forcePermissionLevel': force_permission_level,
        'webhooks': webhook_dicts or None,
    }
    return {name: value for name, value in options.items() if value is not None}


def checksum_request(
    *,
    actor_id: str | None = None,
    task_id: str | None = None,
    run_input: Any = None,
    content_type: str | None = None,
    options: dict[str, Any] | None = None,
    run_name: str | None = None,
    require_json_input: bool = False,
) -> str:
    """Hash the Actor or task, the input, and the run options of a start, as the named child runs spec defines.

    An input that the client would not send as JSON is left out, and a warning says that it was not checked.

    Args:
        actor_id: The Actor to start.
        task_id: The task to start, in place of `actor_id`.
        run_input: Input of the run.
        content_type: Content type of the input.
        options: Run options from `checksum_run_options`.
        run_name: Run name of the call, used in the warning about an input that is not JSON.
        require_json_input: Whether an input that is not JSON raises instead. An implicit run name needs the input,
            since without it calls with different inputs would get the same name.

    Raises:
        TypeError: If `require_json_input` is set and the client would not send the input as JSON.
    """
    request: dict[str, Any] = (
        {'type': 'actor', 'id': actor_id} if actor_id is not None else {'type': 'task', 'id': task_id}
    )
    try:
        json_input = _to_json_input(run_input, content_type)
    except TypeError as exc:
        if require_json_input:
            raise TypeError(
                f'An implicit run name needs a JSON input, but {exc}. Pass a `run_name`, or turn '
                '`Configuration.auto_memoize_child_runs` off.'
            ) from exc
        logger.warning(
            'The input of child run "%s" is not JSON (%s), so it was not checked against the recorded run',
            run_name,
            exc,
        )
        json_input = None
    if json_input is not None:
        request['input'] = json_input
    if options:
        request['options'] = options
    serialized = _canonical_json(request)
    return hashlib.sha256(serialized.encode('utf-8', 'surrogatepass')).hexdigest()


async def _get_recorded_run(run_client: RunClientAsync) -> Run | None:
    """Fetch a recorded run, retrying a 404 for a few seconds.

    A run started moments ago, e.g. by a concurrent call under the same key, may not be on every API replica yet,
    and treating it as gone would start a duplicate.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _NOT_FOUND_GRACE_SECS
    while True:
        run = await run_client.get()
        if run is not None or loop.time() >= deadline:
            return run
        await asyncio.sleep(_NOT_FOUND_RETRY_INTERVAL_SECS)


class ChildRunRegistry:
    """Records every child run of this Actor run, so that a migration, reboot, or resurrection of it keeps them.

    The registry is kept in the default key-value store under the `APIFY_ACTOR_CHILD_RUNS` key. Every change is stored
    once the write in progress finishes, together with the other changes made until then. A failed write is logged,
    and the next change stores the registry again. A hard kill of the
    parent between the platform starting the child and that write can still orphan the child, since nothing but the
    platform knows about it.
    """

    def __init__(
        self,
        *,
        enabled: bool = True,
        warn_on_excessive_runs: bool = True,
        max_concurrent_runs: int | None = None,
        default_client: Callable[[], ApifyClientAsync] | None = None,
    ) -> None:
        """Initialize a new instance.

        Args:
            enabled: Whether child run tracking is on.
            warn_on_excessive_runs: Whether to log a warning once the registry holds too many records.
            max_concurrent_runs: How many child runs may be active at once, or `None` for no limit.
            default_client: Returns the client that fetches a run for the concurrency limit, unless the run was
                started or looked up with its own client in this process. It is required with a limit.

        Raises:
            ValueError: If `max_concurrent_runs` is not a positive integer, or is set with tracking off.
        """
        is_integer = isinstance(max_concurrent_runs, int) and not isinstance(max_concurrent_runs, bool)
        if max_concurrent_runs is not None and (not is_integer or max_concurrent_runs < 1):
            raise ValueError(f'`max_concurrent_child_runs` must be a positive integer, got {max_concurrent_runs!r}.')
        if max_concurrent_runs is not None and not enabled:
            raise ValueError(
                '`max_concurrent_child_runs` needs child run tracking, which is turned off with '
                '`track_child_runs=False`.'
            )
        if max_concurrent_runs is not None and default_client is None:
            raise ValueError('The child run registry needs a default client to apply the concurrency limit.')

        self._enabled = enabled
        self._warn_on_excessive_runs = warn_on_excessive_runs
        self._stored = _StoredRegistry()
        self._max_concurrent_runs = max_concurrent_runs
        self._default_client = default_client
        self._admission_lock = asyncio.Lock()
        """Admits the calls that wait for the concurrency limit one at a time, in the order in which they arrived."""
        self._capacity_changed = asyncio.Event()
        """Set when a run may have stopped counting toward the concurrency limit, or the abort began."""
        self._status_observed_at: dict[str, float] = {}
        """Event loop time at which this process last got the status of the run under each key from the API."""
        self._missing_keys: set[str] = set()
        """Keys whose recorded run the API did not return at the last fetch. The run does not count toward the limit
        until that fetch is `STATUS_MAX_AGE_SECS` old."""
        self._records: dict[str, ChildRunRecord] | None = None
        """The `runs` member of the stored registry, once loaded."""
        self._loaded = asyncio.Event()
        """Set once the Actor has read the records from the key-value store, or has failed to."""
        self._lock = asyncio.Lock()
        """Guards loading the registry and writing it."""
        self._change_count = 0
        """Number of changes made to the records in this process."""
        self._written_change_count = 0
        """Number of changes included in the last write of the registry that started."""
        self._key_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        """Serializes `find_or_start` per key. A lock is dropped once no call under its key holds it."""
        self._clients: dict[str, ApifyClientAsync] = {}
        """Client the run under each key was last started or looked up with. Lost with the process."""
        self._abort_task: asyncio.Task[None] | None = None
        """Waits for the abort of the runs marked `abort_with_parent`, up to `ABORT_WITH_PARENT_TIMEOUT_SECS`. Once it
        exists, no run is started or newly marked with `abort_with_parent`."""
        self._abort_requests_task: asyncio.Task[None] | None = None
        """Sends the abort requests. It goes on after the wait for it times out."""
        self._marking_locks: set[asyncio.Lock] = set()
        """Locks held by the calls that can record a run marked `abort_with_parent`. The abort waits for them."""
        self._abort_generation = 0
        """Counts the `reset_abort` calls. An abort that outlives a reset aborts no runs, since the runs it would read
        belong to the next entry of the Actor."""
        self._resource_waits_stopped = asyncio.Event()
        """Set once the abort begins or the parent exits, to wake up the starts that wait for account resources."""
        self._warned_excessive_runs = False
        self._starts_in_flight = 0
        """Number of start requests that are sent and whose runs are not recorded yet."""
        self._no_starts_in_flight = asyncio.Event()
        self._no_starts_in_flight.set()
        self._starts_allowed = asyncio.Event()
        """Cleared while the parent reboots or metamorphs, when it could no longer record a new run."""
        self._starts_allowed.set()
        self._pause_count = 0
        """Number of reboots and metamorphs that hold back the starts. The starts go out only at zero."""
        self._is_closed = False
        """Whether the parent is exiting, after which no run starts."""

    @property
    def is_enabled(self) -> bool:
        """Whether child run tracking is on."""
        return self._enabled

    async def find_or_start(
        self,
        key: str,
        *,
        checksum: str,
        client: ApifyClientAsync,
        start_run: Callable[[], Awaitable[Run]],
        abort_with_parent: bool | None = None,
        wait_for_resources: bool | timedelta = False,
    ) -> tuple[Run, bool]:
        """Return the run recorded under `key`, or start one when there is none.

        A recorded run is returned in whatever status it is in. Only a recorded run that the API no longer knows is
        replaced by a new run under the same key.

        Args:
            key: Key of the child run, unique within the parent run.
            checksum: Hash of the request from `checksum_request`. The recorded run is returned only if it was
                started with the same request.
            client: Client used to look up the recorded run.
            start_run: Starts a new run of the Actor or task.
            abort_with_parent: Whether to abort the run when this Actor run is aborted. `True` and `False` replace
                the value recorded under `key`, and `None` keeps it. A new run records `None` as `False`.
            wait_for_resources: Whether to retry starting a new run while the API rejects it for the memory or
                concurrent-run limit of the account. `True` retries until the run starts, and a `timedelta` stops that
                long after the first rejection and raises the last error.

        Returns:
            The run, and whether it was newly started.

        Raises:
            ValueError: If the run recorded under `key` was started with a different request.
            RuntimeError: If a new run would start while this Actor is exiting, or if this Actor run is being aborted
                or is exiting, and a new run would have to wait for account resources, or `abort_with_parent` is set
                for a new run, or for a recorded active run that is not marked yet. No run is started or returned.
        """
        # Errors name the run by the `run_name` the caller passed, not by its key.
        name = run_name_from_key(key) or key
        async with self._hold(self._key_locks.setdefault(key, asyncio.Lock()), marks=bool(abort_with_parent)):
            record = self._get_records().get(key)

            if record is not None:
                if record.checksum != checksum:
                    raise ValueError(
                        f'The run name "{name}" was already used for a different Actor, task, input or run options. '
                        'Use a unique `run_name` for each child run.'
                    )

                run = await _get_recorded_run(client.run(record.run_id))

                if run is not None:
                    # A status that `update()` recorded during the lookup is at least as recent as the looked-up one.
                    current_record = self._get_records()[key]
                    status = run.status if current_record is record else current_record.status
                    # A run marked only now could be missed by an abort that has read the records already. A finished
                    # run needs no abort.
                    marks_run = (
                        bool(abort_with_parent)
                        and not current_record.abort_with_parent
                        and status not in TERMINAL_RUN_STATUSES
                    )
                    self._check_not_aborting(name, abort_with_parent=marks_run, action='returned')
                    logger.info('Reattaching to child run "%s"', key, extra={'run_id': run.id, 'status': run.status})
                    update: dict[str, Any] = {'status': status}
                    if abort_with_parent is not None:
                        update['abort_with_parent'] = abort_with_parent
                    updated_record = current_record.model_copy(update=update)
                    self._mark_observed(key, run.status)
                    if updated_record != current_record:
                        await self._store(key, updated_record)
                    self._clients[key] = client
                    return run, False

                logger.warning(
                    'Child run "%s" no longer exists, starting a new run in its place',
                    key,
                    extra={'run_id': record.run_id},
                )

            async def record_run(run: Run) -> str:
                new_record = ChildRunRecord(
                    run_id=run.id,
                    status=run.status,
                    abort_with_parent=bool(abort_with_parent),
                    checksum=checksum,
                )
                await self._store(key, new_record)
                return key

            run, _ = await self._start_with_retries(
                name,
                start_run=start_run,
                record_run=record_run,
                abort_with_parent=bool(abort_with_parent),
                wait_for_resources=wait_for_resources,
            )
            self._clients[key] = client
            return run, True

    async def start(
        self,
        *,
        client: ApifyClientAsync,
        start_run: Callable[[], Awaitable[Run]],
        abort_with_parent: bool = False,
        wait_for_resources: bool | timedelta = False,
    ) -> tuple[Run, str]:
        """Start a run without an explicit or implicit run name and record it.

        Args:
            client: Client the run is started with.
            start_run: Starts the run of the Actor or task.
            abort_with_parent: Whether to abort the run when this Actor run is aborted.
            wait_for_resources: Whether to retry the start while the API rejects it for the memory or concurrent-run
                limit of the account, as in `find_or_start`.

        Returns:
            The run, and its key in the registry.

        Raises:
            RuntimeError: If this Actor is exiting, or this Actor run is being aborted or is exiting, and
                `abort_with_parent` is set or the start would have to wait for account resources. No run is started.
        """
        # The lock lets an abort of the child runs wait until the start is recorded.
        async with self._hold(asyncio.Lock(), marks=abort_with_parent):

            async def record_run(run: Run) -> str:
                key = run_key(run.id)
                record = ChildRunRecord(run_id=run.id, status=run.status, abort_with_parent=abort_with_parent)
                await self._store(key, record)
                return key

            run, key = await self._start_with_retries(
                None,
                start_run=start_run,
                record_run=record_run,
                abort_with_parent=abort_with_parent,
                wait_for_resources=wait_for_resources,
            )
            self._clients[key] = client
            return run, key

    async def _start_with_retries(
        self,
        name: str | None,
        *,
        start_run: Callable[[], Awaitable[Run]],
        record_run: Callable[[Run], Awaitable[str]],
        abort_with_parent: bool,
        wait_for_resources: bool | timedelta,
    ) -> tuple[Run, str]:
        """Start a run and record it, retrying the start while the account lacks the resources for the run.

        Between two attempts, the start is not in flight, so it counts neither toward the concurrency limit nor for
        the wait before a reboot, metamorph or exit.

        Returns:
            The run, and its key in the registry.
        """
        deadline: float | None = None
        while True:
            async with self._start_in_flight(name, abort_with_parent=abort_with_parent):
                try:
                    run = await start_run()
                except ApifyApiError as exc:
                    if not _is_resource_rejection(exc, wait_for_resources=wait_for_resources):
                        raise
                    rejection = exc
                else:
                    return run, await record_run(run)
            if deadline is None:
                deadline = _retry_deadline(wait_for_resources=wait_for_resources)
            await self._sleep_before_retry(name, rejection, deadline)

    async def _sleep_before_retry(self, name: str | None, exc: ApifyApiError, deadline: float) -> None:
        """Wait before the next attempt to start a run that the API rejected for lack of account resources.

        Args:
            name: Name of the child run for the log and errors, or `None` for a run without a name.
            exc: The error of the rejected start.
            deadline: Event loop time at which the retrying stops.

        Raises:
            ApifyApiError: `exc`, if the deadline passed.
            RuntimeError: If this Actor run is being aborted or is exiting.
        """
        delay = _retry_delay(exc, deadline)

        run_label = 'a child run' if name is None else f'child run "{name}"'
        if not self._resource_waits_stopped.is_set():
            logger.info('Not enough resources to start %s, retrying in %.3g s: %s', run_label, delay, exc.message)
            try:
                await asyncio.wait_for(self._resource_waits_stopped.wait(), delay)
            except TimeoutError:
                return

        self._check_not_closed(name)
        # The parent is killed soon, and its abort can wait for the lock of this start.
        subject = 'A child run' if name is None else f'Child run "{name}"'
        raise RuntimeError(
            f'{subject} was not started, since this Actor run is being aborted or is exiting, and the account lacks '
            'the resources for the run.'
        ) from exc

    def child_runs(self, default_client: ApifyClientAsync) -> list[ChildRunClient]:
        """Return a client for every recorded run, in recording order.

        Each client comes from the client its key was last started or looked up with in this process, so a run started
        with a custom token uses that token.

        Args:
            default_client: Client used for a key not started or looked up in this process, e.g. one recorded by
                an earlier process of this Actor run.
        """
        child_runs: list[ChildRunClient] = []
        for key, record in self._get_records().items():
            run_client = self._clients.get(key, default_client).run(record.run_id)
            child_run = ChildRunClient(
                run_client, run_name=run_name_from_key(key), abort_with_parent=record.abort_with_parent
            )
            child_runs.append(child_run)
        return child_runs

    async def update(self, key: str, run: Run) -> None:
        """Record the latest observed status of the run recorded under `key`.

        Args:
            key: Key of the child run.
            run: The run as just returned by the API. Nothing is recorded unless it is the run under `key`.
        """
        record = self._get_records().get(key)
        if record is None or record.run_id != run.id:
            return
        self._mark_observed(key, run.status)
        if record.status == run.status:
            return
        await self._store(key, record.model_copy(update={'status': run.status}))

    def last_redirected_log_at(self, key: str, run_id: str) -> datetime | None:
        """Return the timestamp of the last log message redirected from the run recorded under `key`.

        Args:
            key: Key of the child run.
            run_id: ID of the run. `None` is returned unless it is the run under `key`.
        """
        record = self._get_records().get(key)
        if record is None or record.run_id != run_id:
            return None
        return record.last_redirected_log_at

    def is_log_redirect_finished(self, key: str, run: Run) -> bool:
        """Return whether the log of the finished run recorded under `key` was redirected up to its end.

        The log of a run that was resurrected and finished again since then is not redirected up to its end.

        Args:
            key: Key of the child run.
            run: The finished run as just returned by the API. `False` is returned unless it is the run under `key`.
        """
        record = self._get_records().get(key)
        if record is None or record.run_id != run.id or run.finished_at is None:
            return False
        return record.log_redirect_finished_at == run.finished_at

    async def record_redirected_log(
        self, key: str, run_id: str, redirected_at: datetime | None, *, finished_run: Run | None = None
    ) -> None:
        """Record how far the log of the run recorded under `key` was redirected.

        Args:
            key: Key of the child run.
            run_id: ID of the run. Nothing is recorded unless it is the run under `key`.
            redirected_at: Timestamp of the last redirected message. `None`, or a timestamp that is not later than the
                recorded one, keeps the recorded one.
            finished_run: The finished run, if its log was redirected up to its end.
        """
        record = self._get_records().get(key)
        if record is None or record.run_id != run_id:
            return
        update: dict[str, Any] = {}
        recorded_at = record.last_redirected_log_at
        if redirected_at is not None and (recorded_at is None or redirected_at > recorded_at):
            update['last_redirected_log_at'] = redirected_at
        if finished_run is not None and finished_run.finished_at != record.log_redirect_finished_at:
            update['log_redirect_finished_at'] = finished_run.finished_at
        if update:
            await self._store(key, record.model_copy(update=update))

    async def abort_runs_with_parent(self, client: ApifyClientAsync) -> None:
        """Abort every run marked `abort_with_parent`, and refuse to start any more of them.

        Each recorded run with an active status gets one graceful abort request, all in parallel, including the runs
        recorded by earlier processes of this Actor run and the starts in flight once they are recorded. The status each
        request returns is recorded. A failure to abort one run is logged and does not stop the others. Waiting stops
        `ABORT_WITH_PARENT_TIMEOUT_SECS` after the first call, and a later call waits only for what is left of that
        time.

        Args:
            client: Client used for a key not started or looked up in this process, e.g. one recorded by an earlier
                process of this Actor run.
        """
        if self._abort_task is None:
            self._abort_task = asyncio.create_task(self._wait_for_abort_requests(client))
            self._resource_waits_stopped.set()
            # The calls that wait for the concurrency limit hold the locks that the abort waits for, and give up now.
            self._capacity_changed.set()
        # A caller that is cancelled does not cancel the wait of the others.
        await asyncio.shield(self._abort_task)

    def reset_abort(self) -> None:
        """Let runs with `abort_with_parent` start again, and let the next abort send its requests.

        An abort still waiting for a marked start sends no requests. The Actor calls this once it has exited, so that
        it can be entered again in the same process.
        """
        self._abort_task = None
        self._abort_generation += 1
        self._resource_waits_stopped.clear()

    async def _wait_for_abort_requests(self, default_client: ApifyClientAsync) -> None:
        self._abort_requests_task = asyncio.create_task(self._abort_runs_with_parent(default_client))
        try:
            await asyncio.wait_for(asyncio.shield(self._abort_requests_task), ABORT_WITH_PARENT_TIMEOUT_SECS)
        except TimeoutError:
            logger.warning(
                'Stopped waiting for the child runs to be aborted with the parent after %d s',
                ABORT_WITH_PARENT_TIMEOUT_SECS,
            )

    async def _abort_runs_with_parent(self, default_client: ApifyClientAsync) -> None:
        generation = self._abort_generation
        # The abort can begin before the Actor has loaded the registry.
        await self._loaded.wait()
        # Tracking is off, or the Actor failed to load the registry, so it knows no runs to abort.
        if self._records is None:
            return
        # The marked starts in flight hold their locks until their runs are recorded.
        await asyncio.gather(*(self._wait_for_lock(lock) for lock in list(self._marking_locks)))
        if generation != self._abort_generation:
            return
        marked = [
            (key, record)
            for key, record in self._records.items()
            if record.abort_with_parent and record.status not in TERMINAL_RUN_STATUSES
        ]
        await asyncio.gather(*(self._abort(key, record, default_client) for key, record in marked))

    @contextlib.asynccontextmanager
    async def _hold(self, lock: asyncio.Lock, *, marks: bool) -> AsyncGenerator[None]:
        """Hold `lock`, and let the abort wait for it if the call can record a run marked `abort_with_parent`."""
        async with lock:
            if marks:
                self._marking_locks.add(lock)
            try:
                yield
            finally:
                self._marking_locks.discard(lock)

    @staticmethod
    async def _wait_for_lock(lock: asyncio.Lock) -> None:
        async with lock:
            pass

    async def _abort(self, key: str, record: ChildRunRecord, default_client: ApifyClientAsync) -> None:
        run_client = self._clients.get(key, default_client).run(record.run_id)
        try:
            run = await run_client.abort(gracefully=True)
        except NotFoundError:
            logger.debug('Child run "%s" no longer exists', key, extra={'run_id': record.run_id})
        except Exception:
            logger.exception('Failed to abort child run "%s"', key, extra={'run_id': record.run_id})
        else:
            if run.status in _ABORTED_STATUSES:
                logger.info('Aborted child run "%s" with the parent', key, extra={'run_id': record.run_id})
            await self.update(key, run)

    @contextlib.asynccontextmanager
    async def _start_in_flight(self, name: str | None, *, abort_with_parent: bool) -> AsyncGenerator[None]:
        """Count a start from the moment its request is sent until its run is recorded.

        The start first waits for the concurrency limit. A parent that is about to reboot or metamorph holds the start
        back, and an exiting parent rejects it. A start with `abort_with_parent` is checked against the abort only once
        it is no longer held back.

        Raises:
            RuntimeError: If the parent is exiting, `abort_with_parent` is set and this Actor run is being aborted, or
                the start would have to wait for the concurrency limit while this Actor run is being aborted.
        """
        while True:
            # A parent that is about to reboot or metamorph sends no more start requests.
            await self._starts_allowed.wait()
            self._check_not_closed(name)
            await self._wait_for_capacity(name)
            self._check_not_closed(name)
            # A reboot or metamorph may have begun during the wait for the concurrency limit, or after `resume_starts`
            # woke this start.
            if self._starts_allowed.is_set():
                break
        self._check_not_aborting(name, abort_with_parent=abort_with_parent)
        # Nothing is awaited between the check of the limit and this count, so no other start takes the same place.
        self._starts_in_flight += 1
        self._no_starts_in_flight.clear()
        try:
            yield
        finally:
            self._starts_in_flight -= 1
            if self._starts_in_flight == 0:
                self._no_starts_in_flight.set()
            self._capacity_changed.set()

    async def _wait_for_capacity(self, name: str | None) -> None:
        """Wait until fewer child runs than the concurrency limit are active.

        The active runs are the recorded runs with an active status and the starts in flight. A recorded status
        that this process did not get from the API in the last `STATUS_MAX_AGE_SECS` is fetched again before it is
        counted, which covers every status loaded from an earlier process.

        Raises:
            RuntimeError: If the start would have to wait while this Actor run is being aborted, or while this Actor
                is exiting.
        """
        if self._max_concurrent_runs is None:
            return

        subject = 'A child run' if name is None else f'Child run "{name}"'
        async with self._admission_lock:
            is_waiting = False
            while True:
                # Cleared before the count, so that a change during the refresh below wakes the wait at once.
                self._capacity_changed.clear()
                if self._count_active() < self._max_concurrent_runs:
                    return
                # Checked before any fetch, since the abort waits for the calls that hold a marking lock.
                self._check_not_closed(name)
                if self._abort_task is not None:
                    raise RuntimeError(
                        f'{subject} was not started, since this Actor run is being aborted or is exiting, and the '
                        f'limit of {self._max_concurrent_runs} concurrent child runs is reached.'
                    )
                # A stale status can only make the count too high, so the runs are fetched only at the limit.
                if await self._refresh_stale_statuses():
                    continue
                if not is_waiting:
                    is_waiting = True
                    logger.info(
                        '%s is waiting, since the limit of %d concurrent child runs is reached',
                        subject,
                        self._max_concurrent_runs,
                    )
                # Wake up without a change as well, to fetch the runs whose status got stale.
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._capacity_changed.wait(), STATUS_MAX_AGE_SECS)

    def _count_active(self) -> int:
        loop = asyncio.get_running_loop()
        active = self._starts_in_flight
        for key, record in self._get_records().items():
            if record.status in TERMINAL_RUN_STATUSES:
                continue
            # A run that the API did not return counts again once that answer is stale, so that it is fetched again.
            observed_at = self._status_observed_at.get(key, -math.inf)
            if key in self._missing_keys and loop.time() - observed_at < STATUS_MAX_AGE_SECS:
                continue
            active += 1
        return active

    def _mark_observed(self, key: str, status: str) -> None:
        """Note that the API just returned the run under `key` with `status`."""
        self._status_observed_at[key] = asyncio.get_running_loop().time()
        self._missing_keys.discard(key)
        if status in TERMINAL_RUN_STATUSES:
            self._capacity_changed.set()

    async def _refresh_stale_statuses(self) -> bool:
        """Fetch the recorded runs whose active status this process did not get from the API recently.

        A run that finished without a call waiting for it stops counting toward the concurrency limit this way. The
        fetches stop once `_capacity_changed` is set, e.g. by the abort, and then nothing is updated.

        Returns:
            Whether a run stopped counting toward the concurrency limit.
        """
        if self._default_client is None:
            return False

        loop = asyncio.get_running_loop()
        stale_keys = [
            key
            for key, record in self._get_records().items()
            if record.status not in TERMINAL_RUN_STATUSES
            and loop.time() - self._status_observed_at.get(key, -math.inf) >= STATUS_MAX_AGE_SECS
        ]
        if not stale_keys:
            return False

        default_client = self._default_client()
        records = self._get_records()
        run_clients: list[RunClientAsync] = []
        for key in stale_keys:
            client = self._clients.get(key, default_client)
            run_clients.append(client.run(records[key].run_id))

        async def fetch_runs() -> list[Run | BaseException | None]:
            fetches = [run_client.get() for run_client in run_clients]
            return await asyncio.gather(*fetches, return_exceptions=True)

        fetching = asyncio.create_task(fetch_runs())
        capacity_changed = asyncio.create_task(self._capacity_changed.wait())
        try:
            await asyncio.wait({fetching, capacity_changed}, return_when=asyncio.FIRST_COMPLETED)
        except BaseException:
            fetching.cancel()
            raise
        finally:
            capacity_changed.cancel()
        if not fetching.done():
            # A run stopped counting, the abort began or the parent is exiting, so the caller counts the runs again.
            fetching.cancel()
            return False
        fetched_runs = fetching.result()

        freed = False
        changed_records: dict[str, ChildRunRecord] = {}
        for key, fetched_run in zip(stale_keys, fetched_runs, strict=True):
            self._status_observed_at[key] = loop.time()
            if fetched_run is None or isinstance(fetched_run, (UnauthorizedError, ForbiddenError)):
                # The run does not count while the API does not return it, or the client may not read it, e.g. a run
                # started with another token by an earlier process. It counted until this fetch, since its last answer
                # was stale. A later refresh fetches it again.
                freed = True
                self._missing_keys.add(key)
                continue
            if isinstance(fetched_run, BaseException):
                # The run keeps counting, and a later refresh fetches it again.
                logger.warning('Failed to fetch child run "%s" for the concurrency limit', key, exc_info=fetched_run)
                continue
            record = records.get(key)
            # A call under the key may have replaced the run in the meantime.
            if record is None or record.run_id != fetched_run.id:
                continue
            self._mark_observed(key, fetched_run.status)
            if record.status == fetched_run.status:
                continue
            freed = freed or fetched_run.status in TERMINAL_RUN_STATUSES
            changed_records[key] = record.model_copy(update={'status': fetched_run.status})
        if changed_records:
            await self._store_records(changed_records)
        return freed

    def pause_starts(self) -> None:
        """Hold back the start requests that are not sent yet.

        A parent that reboots or metamorphs calls this first. The process can stop before it records a run that it
        starts from here on, and its next process would not know about the run.
        """
        self._pause_count += 1
        self._starts_allowed.clear()

    def resume_starts(self) -> None:
        """End one `pause_starts`, after a reboot or a metamorph that failed.

        The start requests go out again once every reboot and metamorph that paused them has failed.
        """
        self._pause_count -= 1
        if self._pause_count == 0:
            self._starts_allowed.set()

    def close(self) -> None:
        """Reject every start that is not sent yet, since the parent is exiting."""
        self._is_closed = True
        # Wake the starts held back by a reboot or metamorph, and the ones waiting for the concurrency limit or for
        # account resources, so that they raise.
        self._starts_allowed.set()
        self._capacity_changed.set()
        self._resource_waits_stopped.set()

    async def wait_for_starts_in_flight(self, *, deadline: float | None = None) -> None:
        """Wait until every start request that is already sent has its run recorded.

        A parent that reboots, metamorphs or exits calls this, so that its next process, or the target of the
        metamorph, finds every started run in the registry.

        Args:
            deadline: Event loop time at which the wait stops. By default, the wait takes at most
                `STARTS_IN_FLIGHT_TIMEOUT_SECS`.
        """
        if deadline is None:
            deadline = asyncio.get_running_loop().time() + STARTS_IN_FLIGHT_TIMEOUT_SECS
        try:
            async with asyncio.timeout_at(deadline):
                # A start can go out right after the last one is recorded, before this waiter wakes up.
                while self._starts_in_flight:
                    await self._no_starts_in_flight.wait()
        except TimeoutError:
            logger.warning('Child run starts in flight did not finish in time, so their runs may not be recorded')

    def _check_not_closed(self, name: str | None) -> None:
        if self._is_closed:
            subject = 'A child run' if name is None else f'Child run "{name}"'
            raise RuntimeError(f'{subject} was not started, since this Actor is exiting.')

    def _check_not_aborting(
        self, name: str | None, *, abort_with_parent: bool, action: Literal['started', 'returned'] = 'started'
    ) -> None:
        if abort_with_parent and self._abort_task is not None:
            subject = 'A child run' if name is None else f'Child run "{name}"'
            raise RuntimeError(
                f'{subject} with `abort_with_parent` was not {action}, since this Actor run is being aborted or is '
                'exiting.'
            )

    async def load(self) -> None:
        """Read the records from the key-value store, replacing any read before, and allow starts again.

        Reading does nothing with tracking off. The Actor calls this when it enters its context, also again after it
        exited it in the same process.

        Raises:
            ValueError: If the stored registry is malformed.
        """
        self._is_closed = False
        self._resource_waits_stopped.clear()
        self._pause_count = 0
        self._starts_allowed.set()
        async with self._lock:
            try:
                if self._enabled:
                    key_value_store = await _open_default_key_value_store()
                    stored = await key_value_store.get_value(CHILD_RUNS_KEY)
                    try:
                        self._stored = _StoredRegistry.model_validate({} if stored is None else stored)
                    except ValidationError as exc:
                        raise ValueError(
                            f'The child run registry under the "{CHILD_RUNS_KEY}" key in the key-value store is '
                            'malformed.'
                        ) from exc
                    self._records = self._stored.runs
                    self._warn_if_excessive()
            finally:
                self._loaded.set()

    def stop_waiting_for_load(self) -> None:
        """Release an abort of the child runs that waits for the registry, when the Actor fails before it loads it."""
        self._loaded.set()

    def _get_records(self) -> dict[str, ChildRunRecord]:
        if self._records is None:
            raise RuntimeError('The child run registry is not loaded.')
        return self._records

    async def _store(self, key: str, record: ChildRunRecord) -> None:
        """Put `record` under `key`, and store the registry."""
        await self._store_records({key: record})

    async def _store_records(self, changed_records: dict[str, ChildRunRecord]) -> None:
        """Put each record of `changed_records` under its key, and store the registry.

        The records are put in place before the first `await`, so a caller that reads a record and stores a changed
        copy of it undoes no concurrent change. The registry is written once the write in progress finishes, and the
        changes made until then are written together.

        A failed write is logged and does not raise, since the run it records may already be started, and a caller that
        retries would start a duplicate. The records stay in memory, and the next change stores them again.
        """
        records = self._get_records()
        for key, record in changed_records.items():
            records[key] = record
            self._mark_observed(key, record.status)
        self._warn_if_excessive()
        self._change_count += 1
        change = self._change_count

        async with self._lock:
            # A write that started after this change has written it.
            if self._written_change_count >= change:
                return
            self._written_change_count = self._change_count
            registry = self._stored.model_dump(mode='json', by_alias=True)
            try:
                key_value_store = await _open_default_key_value_store()
                await key_value_store.set_value(CHILD_RUNS_KEY, registry)
            except Exception:
                logger.exception('Failed to store the child run registry, the next change stores it again')

    def _warn_if_excessive(self) -> None:
        if (
            not self._warn_on_excessive_runs
            or self._warned_excessive_runs
            or len(self._get_records()) <= EXCESSIVE_CHILD_RUNS_THRESHOLD
        ):
            return
        self._warned_excessive_runs = True
        logger.warning(
            'Too many child runs (%d). Tracking them can cause performance issues and excessive key-value store '
            'usage. Turn child run tracking off with `Actor(track_child_runs=False)`, or mute this warning with '
            '`Actor(disable_excessive_child_run_warning=True)`.',
            len(self._get_records()),
        )
