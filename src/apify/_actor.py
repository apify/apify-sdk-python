from __future__ import annotations

import asyncio
import json
import math
import sys
import warnings
from contextlib import AsyncExitStack, ExitStack
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from functools import cached_property, partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, TypeVar, cast, overload

from lazy_object_proxy import Proxy
from more_itertools import flatten
from pydantic import AliasChoices

from apify_client import ApifyClientAsync
from crawlee import service_locator
from crawlee.errors import ServiceConflictError
from crawlee.events import (
    Event,
    EventAbortingData,
    EventCrawlerStatusData,
    EventExitData,
    EventListener,
    EventMigratingData,
    EventPersistStateData,
    EventSystemInfoData,
)

from apify._charging import (
    DEFAULT_DATASET_ITEM_EVENT,
    ChargeResult,
    ChargingManager,
    ChargingManagerImplementation,
    charge_lock_if_charging,
)
from apify._child_runs import (
    RUN_NAME_PATTERN,
    STARTS_IN_FLIGHT_TIMEOUT_SECS,
    TERMINAL_RUN_STATUSES,
    ChildRunRegistry,
    checksum_request,
    checksum_run_options,
    implicit_key,
    name_key,
    resendable_run_input,
    start_untracked_run,
)
from apify._configuration import Configuration
from apify._consts import (
    EVENT_LISTENERS_TIMEOUT,
    EXIT_CODE_ERROR_USER_FUNCTION_THREW,
    STATUS_MESSAGE_UPDATE_TIMEOUT,
    ActorEnvVars,
    ApifyEnvVars,
)
from apify._crypto import decrypt_input_secrets, load_private_key
from apify._proxy_configuration import ProxyConfiguration
from apify._utils import docs_group, docs_name, ensure_context, get_system_info, is_running_in_ipython
from apify._webhook import to_client_representations
from apify.events import ApifyEventManager, EventManager, LocalEventManager
from apify.log import _configure_logging, logger
from apify.storage_clients import ApifyStorageClient, SmartApifyStorageClient
from apify.storage_clients._file_system import ApifyFileSystemStorageClient
from apify.storages import Dataset, KeyValueStore, RequestQueue

if TYPE_CHECKING:
    import logging
    from collections.abc import Awaitable, Callable, Mapping, MutableMapping, Sequence
    from decimal import Decimal
    from types import TracebackType
    from typing import Self

    from apify_client._literals import ActorPermissionLevel
    from apify_client._models import Run
    from apify_client._resource_clients import RunClientAsync
    from apify_client.types import StreamedBodySource
    from crawlee._types import JsonSerializable
    from crawlee.proxy_configuration import _NewUrlFunction

    from apify._child_runs import ChildRunClient
    from apify._webhook import Webhook

    RunInput = Mapping[str, Any] | Sequence[Mapping[str, Any]] | bytes | bytearray | str | StreamedBodySource
    """Type for the `run_input` parameter on `Actor.start`, `Actor.call`, and `Actor.metamorph`.

    A `dict`, or a list or tuple of `dict`s, is serialized to JSON when `content_type` is unset or JSON. Bytes and a
    string are sent as they are, typically with a `content_type`, and a `StreamedBodySource` is streamed to the API in
    chunks. An Actor with an input schema accepts only a JSON object.
    """

MainReturnType = TypeVar('MainReturnType')

_FINISHED_RUN_LOG_TIMEOUT = timedelta(seconds=30)
"""How long the redirect of the log of an already finished child run takes at most."""

_ensure_context = ensure_context('_active')


def _warn_child_runs_experimental() -> None:
    warnings.warn(
        'Child run features (`run_name`, `abort_with_parent`, `Actor.child_runs()`, '
        '`Configuration.auto_memoize_child_runs` and `max_concurrent_child_runs`) are experimental. Their behavior and '
        'interface may change in future versions.',
        UserWarning,
        # This helper, the SDK method, and its `ensure_context` wrapper sit between the warning and the caller.
        stacklevel=4,
    )


def _warn_max_items_deprecated() -> None:
    warnings.warn(
        '`max_items` is deprecated and will be removed in version 5.0.0. It works only with legacy pay-per-result '
        'Actors. Use `max_total_charge_usd` instead.',
        FutureWarning,
        # This helper, the SDK method, and its `ensure_context` wrapper sit between the warning and the caller.
        stacklevel=4,
    )


@docs_name('Actor')
@docs_group('Actor')
class _ActorType:
    """The core class for building Actors on the Apify platform.

    Actors are serverless programs running in the cloud that can perform anything from simple actions
    (such as filling out a web form or sending an email) to complex operations (such as crawling an
    entire website or removing duplicates from a large dataset). They are packaged as Docker containers
    which accept well-defined JSON input, perform an action, and optionally produce well-defined output.

    ### References

    - Apify platform documentation: https://docs.apify.com/platform/actors
    - Actor whitepaper: https://whitepaper.actor/

    ### Usage

    ```python
    import asyncio

    import httpx2
    from apify import Actor
    from bs4 import BeautifulSoup


    async def main() -> None:
        async with Actor:
            actor_input = await Actor.get_input()
            async with httpx2.AsyncClient() as client:
                response = await client.get(actor_input['url'])
            soup = BeautifulSoup(response.content, 'html.parser')
            data = {
                'url': actor_input['url'],
                'title': soup.title.string if soup.title else None,
            }
            await Actor.push_data(data)

    if __name__ == '__main__':
        asyncio.run(main())
    ```
    """

    _ACTOR_STATE_KEY = 'APIFY_GLOBAL_STATE'

    def __init__(
        self,
        configuration: Configuration | None = None,
        *,
        configure_logging: bool = True,
        exit_process: bool | None = None,
        exit_code: int = 0,
        status_message: str | None = None,
        event_listeners_timeout: timedelta | None = EVENT_LISTENERS_TIMEOUT,
        cleanup_timeout: timedelta = timedelta(seconds=30),
        track_child_runs: bool = True,
        disable_excessive_child_run_warning: bool = False,
        max_concurrent_child_runs: int | None = None,
    ) -> None:
        """Initialize a new instance.

        Args:
            configuration: The Actor configuration to use. If not provided, a default configuration is created.
            configure_logging: Whether to set up the default logging configuration.
            exit_process: Whether the Actor should call `sys.exit` when the context manager exits.
                Defaults to True, except in IPython and Scrapy environments.
            exit_code: The exit code the Actor should use when exiting.
            status_message: Final status message to display upon Actor termination.
            event_listeners_timeout: Maximum time to wait for Actor event listeners to complete before exiting.
            cleanup_timeout: Maximum time to wait for cleanup tasks to finish.
            track_child_runs: Whether to record every run started by `Actor.start`, `Actor.call`, `Actor.start_task`
                and `Actor.call_task` in the child run registry, which is kept in the default key-value store under the
                `APIFY_ACTOR_CHILD_RUNS` key. `False` turns off `Actor.child_runs()`, `run_name` and
                `abort_with_parent` too. Child run tracking is experimental, so its behavior and interface may change
                in future versions.
            disable_excessive_child_run_warning: Whether to mute the warning logged once the child run registry holds
                many records.
            max_concurrent_child_runs: How many child runs may be active at once, or `None` for no limit. At the
                limit, `Actor.start`, `Actor.call`, `Actor.start_task` and `Actor.call_task` wait to start a new run,
                in the order in which they reach the limit, until another one finishes. A call that returns a recorded
                run under its run name does not wait. The limit is enforced across Actor migrations. Once this Actor
                run is being aborted or is exiting, a call that would have to wait raises a `RuntimeError`. It needs
                child run tracking. The limit is experimental, so its behavior and interface may change in future
                versions.
        """
        self._configuration = configuration
        self._configure_logging = configure_logging
        self._exit_process = self._get_default_exit_process() if exit_process is None else exit_process
        self._exit_code = exit_code
        self._status_message = status_message
        self._event_listeners_timeout = event_listeners_timeout
        self._cleanup_timeout = cleanup_timeout

        # Actor state when this method is being executed is unpredictable.
        # Actor can be initialized by lazy object proxy or by user directly, or by both.
        # Until `init` method is run, this state of uncertainty remains. This is the reason why any setting done here in
        # `__init__` method should not be considered final.

        self._apify_client: ApifyClientAsync | None = None

        # Keep track of all used state stores to persist their values on exit
        self._use_state_stores: set[str | None] = set()

        if max_concurrent_child_runs is not None:
            _warn_child_runs_experimental()
        self._child_run_registry = ChildRunRegistry(
            enabled=track_child_runs,
            warn_on_excessive_runs=not disable_excessive_child_run_warning,
            max_concurrent_runs=max_concurrent_child_runs,
            default_client=lambda: self.apify_client,
        )

        self._runs_with_redirected_log: set[str | None] = set()
        """IDs of the runs whose log a call of this Actor redirects right now."""

        self._internal_listeners = ExitStack()
        """Removes the listeners the Actor registered on the event manager, when the Actor leaves its context."""

        self._active = False
        """Whether the Actor instance is currently active (initialized and within context)."""

        self._is_rebooting = False
        """Whether the Actor is currently rebooting."""

        self._is_metamorphing = False
        """Whether the Actor run was metamorphed into another Actor."""

        self._is_exiting = False
        """Whether the Actor is currently exiting."""

        self._status_message_lock = asyncio.Lock()
        """Serializes forwarded crawler status messages with the terminal status message."""

    async def __aenter__(self) -> Self:
        """Enter the Actor context.

        Initializes the Actor when used in an `async with` block. This method:

        - Sets up local or cloud storage clients depending on whether the Actor runs locally or on the Apify platform.
        - Configures the event manager and starts periodic state persistence.
        - Initializes the charging manager for handling charging events.
        - Loads the child runs recorded by an earlier process of this Actor run, unless child run tracking is off.
        - On the Apify platform, forwards the status messages of Crawlee crawlers to the run status message.
        - Configures logging after all core services are registered.

        This method must be called exactly once per Actor instance. Re-initializing an Actor or having multiple
        active Actor instances is not standard usage and may lead to warnings or unexpected behavior.
        """
        if self._active:
            raise RuntimeError('The Actor was already initialized!')

        # Initialize configuration first - it's required for the next steps.
        if self._configuration:
            # User provided explicit configuration - register it in the service locator.
            service_locator.set_configuration(self.configuration)
        else:
            # No explicit configuration provided - trigger creation of default configuration.
            _ = self.configuration

        # Configure logging based on the configuration, any logs before this point are lost.
        if self._configure_logging:
            _configure_logging()
            self.log.debug('Logging configured')

        self.log.info('Initializing Actor', extra=get_system_info())
        self.log.debug('Configuration initialized')

        if self.configuration.auto_memoize_child_runs and not self._child_run_registry.is_enabled:
            raise ValueError(
                '`Configuration.auto_memoize_child_runs` needs child run tracking, which is turned off with '
                '`track_child_runs=False`.'
            )

        # Update the global Actor proxy to refer to this instance.
        cast('Proxy', Actor).__wrapped__ = self  # ty: ignore[invalid-assignment]
        self._is_exiting = False
        self._status_message_lock = asyncio.Lock()

        # Initialize the storage client and register it in the service locator.
        _ = self._storage_client
        self.log.debug('Storage client initialized')

        # Undoes the initialization if it fails, since a failed `__aenter__` gets no `__aexit__`.
        async with AsyncExitStack() as rollback:
            # Initialize the event manager and register it in the service locator.
            await self.event_manager.__aenter__()
            rollback.push_async_callback(self.event_manager.__aexit__, None, None, None)
            # Only the platform emits `ABORTING`, and it does so through `ApifyEventManager`.
            if isinstance(self.event_manager, ApifyEventManager):
                remove_listener = self.event_manager._on_internal(  # noqa: SLF001
                    event=Event.ABORTING, listener=self._abort_child_runs
                )
                self._internal_listeners.callback(remove_listener)
            rollback.callback(self._internal_listeners.close)
            # An `ABORTING` listener that already runs waits for the registry, which a failed init never loads.
            rollback.callback(self._child_run_registry.stop_waiting_for_load)
            self.log.debug('Event manager initialized')

            # Initialize the charging manager.
            await self._charging_manager_implementation.__aenter__()
            rollback.push_async_callback(self._charging_manager_implementation.__aexit__, None, None, None)
            self.log.debug('Charging manager initialized')

            # Mark initialization as complete and update global state.
            self._active = True

            def deactivate() -> None:
                self._active = False

            rollback.callback(deactivate)

            if not Actor.is_at_home():
                # Make sure that the input related KVS is initialized to ensure that the input aware client is used
                await self.open_key_value_store()

            await self._child_run_registry.load()

            # The Actor context now owns everything entered above, and `__aexit__` leaves it.
            rollback.pop_all()

        if self.is_at_home():
            self.event_manager.on(event=Event.CRAWLER_STATUS, listener=self._forward_crawler_status)

        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        exc_traceback: TracebackType | None,
    ) -> None:
        """Exit the Actor context.

        If the block raises a regular exception, the Actor fails with `EXIT_CODE_ERROR_USER_FUNCTION_THREW`,
        unless an exit code was already set explicitly (e.g. via `fail(exit_code=...)`). A `SystemExit` keeps
        its own exit code, while `KeyboardInterrupt` and `asyncio.CancelledError` are re-raised after cleanup
        so interrupt and cancellation semantics are preserved. Otherwise, the Actor exits cleanly. In every
        case the Actor:

        - Stops forwarding crawler status messages to the run status message.
        - Aborts the child runs started with `abort_with_parent`, waiting up to 10 s.
        - Emits the `EXIT` event.
        - Cancels periodic `PERSIST_STATE` events.
        - Sends a final `PERSIST_STATE` event.
        - Waits for all event listeners to finish.
        - Stops the event manager.
        - With child run tracking on, rejects new child run starts, and waits for the ones already sent to be
          recorded, up to 10 s from the beginning of the exit.
        - Stops the charging manager.
        - Optionally terminates the process with the selected exit code.
        """
        if self._is_exiting:
            return

        if not self._active:
            raise RuntimeError('The _ActorType is not active. Use it within the async context.')

        # Only a regular `Exception` (or `SystemExit`, below) is a failure. Any other `BaseException`
        # (Ctrl+C, cancellation, ...) is a control-flow signal: clean up, then let it propagate.
        reraise_control_flow = exc_value is not None and not isinstance(exc_value, (Exception, SystemExit))

        if isinstance(exc_value, SystemExit):
            # Keep the code from `sys.exit()` (no argument means a clean exit).
            code = exc_value.code
            self.exit_code = code if isinstance(code, int) else 0 if code is None else 1
        elif isinstance(exc_value, Exception) and not is_running_in_ipython():
            # In IPython we don't call `sys.exit()`, so the traceback prints on its own.
            # `error(exc_info=...)` not `exception()`: there is no ambient exception outside an `except` block.
            self.log.error('Actor failed with an exception', exc_info=exc_value)
            # Fall back to the error code only if the caller hasn't chosen one (e.g. via `fail(exit_code=...)`).
            if self.exit_code == 0:
                self.exit_code = EXIT_CODE_ERROR_USER_FUNCTION_THREW

        self._is_exiting = True
        self.log.info('Exiting Actor', extra={'exit_code': self.exit_code})

        # Stop forwarding crawler status messages, so that none of them overwrites the terminal one.
        self.event_manager.off(event=Event.CRAWLER_STATUS, listener=self._forward_crawler_status)

        async def finalize() -> None:
            starts_deadline = asyncio.get_running_loop().time() + STARTS_IN_FLIGHT_TIMEOUT_SECS

            # After a reboot or metamorph, the run goes on in a new container, which still needs its child runs.
            if self._child_run_registry.is_enabled and not self._is_rebooting and not self._is_metamorphing:
                await self._abort_child_runs()

            if self.status_message is not None:
                try:
                    async with self._status_message_lock:
                        await self.set_status_message(self.status_message, is_terminal=True)
                except Exception:
                    self.log.exception('Failed to set terminal status message')

            self.event_manager.emit(event=Event.EXIT, event_data=EventExitData())

            # Sleep for a bit so that the listeners have a chance to trigger
            await asyncio.sleep(0.1)

            if self._event_listeners_timeout:
                await self.event_manager.wait_for_all_listeners_to_complete(timeout=self._event_listeners_timeout)

            try:
                await self.event_manager.__aexit__(None, None, None)
            except Exception:
                self.log.exception('Failed to exit event manager')

            # The `EXIT` and final `PERSIST_STATE` listeners can still start child runs. A later process of this Actor
            # run, e.g. after a resurrection, gets every started run back.
            self._child_run_registry.close()
            await self._child_run_registry.wait_for_starts_in_flight(deadline=starts_deadline)

            try:
                await self._charging_manager_implementation.__aexit__(None, None, None)
            except Exception:
                self.log.exception('Failed to exit charging manager')

            # Persist Actor state
            try:
                await self._save_actor_state()
            except Exception:
                self.log.exception('Failed to save Actor state')

        try:
            await asyncio.wait_for(finalize(), self._cleanup_timeout.total_seconds())
        except TimeoutError:
            self.log.exception('Actor cleanup timed out')
        finally:
            self._internal_listeners.close()
            self._active = False
            self._is_rebooting = False
            self._is_metamorphing = False
            self._child_run_registry.reset_abort()

        if reraise_control_flow:
            # Return without `sys.exit()` so the original exception re-raises.
            return

        if self._exit_process:
            sys.exit(self.exit_code)

    def __repr__(self) -> str:
        if self is cast('Proxy', Actor).__wrapped__:
            return '<apify.Actor>'

        return super().__repr__()

    def __call__(
        self,
        configuration: Configuration | None = None,
        *,
        configure_logging: bool = True,
        exit_process: bool | None = None,
        exit_code: int = 0,
        event_listeners_timeout: timedelta | None = EVENT_LISTENERS_TIMEOUT,
        status_message: str | None = None,
        cleanup_timeout: timedelta = timedelta(seconds=30),
        track_child_runs: bool = True,
        disable_excessive_child_run_warning: bool = False,
        max_concurrent_child_runs: int | None = None,
    ) -> Self:
        """Make a new Actor instance with a non-default configuration.

        This is necessary due to the lazy object proxying of the global `Actor` instance.
        """
        return self.__class__(
            configuration=configuration,
            configure_logging=configure_logging,
            exit_process=exit_process,
            exit_code=exit_code,
            event_listeners_timeout=event_listeners_timeout,
            status_message=status_message,
            cleanup_timeout=cleanup_timeout,
            track_child_runs=track_child_runs,
            disable_excessive_child_run_warning=disable_excessive_child_run_warning,
            max_concurrent_child_runs=max_concurrent_child_runs,
        )

    @property
    def log(self) -> logging.Logger:
        """Logger configured for this Actor."""
        return logger

    @property
    def exit_code(self) -> int:
        """The exit code the Actor will use when exiting."""
        return self._exit_code

    @exit_code.setter
    def exit_code(self, value: int) -> None:
        self._exit_code = value

    @property
    def status_message(self) -> str | None:
        """The final status message that the Actor will display upon termination."""
        return self._status_message

    @status_message.setter
    def status_message(self, value: str | None) -> None:
        self._status_message = value

    @property
    def apify_client(self) -> ApifyClientAsync:
        """Asynchronous Apify client for interacting with the Apify API."""
        if not self._apify_client:
            self._apify_client = self.new_client()
        return self._apify_client

    @_ensure_context
    async def child_runs(self) -> list[ChildRunClient]:
        """Return a client for every child run of this Actor run, in the order in which the runs were started.

        Every run started by `Actor.start`, `Actor.call`, `Actor.start_task` or `Actor.call_task` is listed, also one
        started by an earlier process of this Actor run, before a migration, reboot or resurrection. Each client has
        the read-only `abort_with_parent` property:

        ```python
        child_runs = await Actor.child_runs()
        marked = [client for client in child_runs if client.abort_with_parent]
        await asyncio.gather(*(client.wait_for_finish() for client in marked))
        ```

        `abort_with_parent` is a snapshot from the time of the call, and `await client.get()` returns the current run.
        A run started or returned with a custom `token` in this process has a client with that token. Tokens are not
        stored, so a run recorded by an earlier process has the default client.

        Raises:
            RuntimeError: If child run tracking is turned off with `track_child_runs=False`.

        Warning:
            This is an experimental feature. The behavior and interface may change in future versions.
        """
        _warn_child_runs_experimental()
        if not self._child_run_registry.is_enabled:
            raise RuntimeError('`Actor.child_runs()` is not available, since child run tracking is turned off.')
        return self._child_run_registry.child_runs(self.apify_client)

    @cached_property
    def configuration(self) -> Configuration:
        """Actor configuration, uses the default instance if not explicitly set."""
        if self._configuration:
            return self._configuration

        try:
            # Set implicit default Apify configuration, unless configuration was already set.
            implicit_configuration = Configuration()
            service_locator.set_configuration(implicit_configuration)
            self._configuration = implicit_configuration
        except ServiceConflictError:
            self.log.debug(
                'Configuration in service locator was set explicitly before Actor.init was called.'
                'Using the existing configuration as implicit configuration for the Actor.'
            )

        # Use the configuration from the service locator
        self._configuration = Configuration.get_global_configuration()
        return self._configuration

    @cached_property
    def event_manager(self) -> EventManager:
        """Manages Apify platform events.

        It uses `ApifyEventManager` on the Apify platform and `LocalEventManager` otherwise.
        """
        try:
            event_manager = (
                ApifyEventManager(
                    configuration=self.configuration,
                    persist_state_interval=self.configuration.persist_state_interval,
                )
                if self.is_at_home()
                else LocalEventManager(
                    system_info_interval=self.configuration.system_info_interval,
                    persist_state_interval=self.configuration.persist_state_interval,
                )
            )
            service_locator.set_event_manager(event_manager)
        except ServiceConflictError:
            self.log.debug(
                'Event manager already exists in service locator (set by previous Actor context or explicitly by '
                'user). Using the existing event manager.'
            )
            # Use the event manager from the service locator
            event_manager = service_locator.get_event_manager()

        return event_manager

    @cached_property
    def _charging_manager_implementation(self) -> ChargingManagerImplementation:
        return ChargingManagerImplementation(self.configuration, self.apify_client)

    @cached_property
    def _storage_client(self) -> SmartApifyStorageClient:
        """Storage client used by the Actor.

        Depending on the initialization of the service locator the client can be created in different ways.
        """
        try:
            # Nothing was set by the user.
            implicit_storage_client = SmartApifyStorageClient(
                local_storage_client=ApifyFileSystemStorageClient(), cloud_storage_client=ApifyStorageClient()
            )
            service_locator.set_storage_client(implicit_storage_client)
        except ServiceConflictError:
            self.log.debug(
                'Storage client in service locator was set explicitly before Actor.init was called. '
                'Using the existing storage client as implicit storage client for the Actor.'
            )
        else:
            return implicit_storage_client

        # User set something in the service locator.
        explicit_storage_client = service_locator.get_storage_client()
        if isinstance(explicit_storage_client, SmartApifyStorageClient):
            # The client was manually set to the right type in the service locator. This is the explicit way.
            return explicit_storage_client

        raise RuntimeError(
            'The storage client in the service locator has to be instance of SmartApifyStorageClient. If you want to '
            'set the storage client manually you have to call '
            '`service_locator.set_storage_client(SmartApifyStorageClient(...))` before entering Actor context or '
            'awaiting `Actor.init`.'
        )

    async def init(self) -> None:
        """Initialize the Actor without using context-manager syntax.

        Equivalent to `await Actor.__aenter__()`.
        """
        await self.__aenter__()

    async def exit(
        self,
        *,
        exit_code: int = 0,
        status_message: str | None = None,
        event_listeners_timeout: timedelta | None = EVENT_LISTENERS_TIMEOUT,
        cleanup_timeout: timedelta = timedelta(seconds=30),
    ) -> None:
        """Exit the Actor without using context-manager syntax.

        Equivalent to `await Actor.__aexit__()`.

        Args:
            exit_code: The exit code the Actor should use when exiting.
            status_message: Final status message to display upon Actor termination.
            event_listeners_timeout: Maximum time to wait for Actor event listeners to complete before exiting.
            cleanup_timeout: Maximum time to wait for cleanup tasks to finish.
        """
        self.exit_code = exit_code
        self.status_message = status_message
        self._event_listeners_timeout = event_listeners_timeout
        self._cleanup_timeout = cleanup_timeout
        await self.__aexit__(None, None, None)

    async def fail(
        self,
        *,
        exit_code: int = 1,
        exception: BaseException | None = None,
        status_message: str | None = None,
    ) -> None:
        """Fail the Actor instance without using context-manager syntax.

        Equivalent to setting the `self.exit_code` and `self.status_message` properties and using
        `await Actor.__aexit__()`.

        Args:
            exit_code: The exit code with which the Actor should fail (defaults to `1`).
            exception: The exception with which the Actor failed.
            status_message: The final status message that the Actor should display.
        """
        self.exit_code = exit_code
        self.status_message = status_message

        await self.__aexit__(
            exc_type=type(exception) if exception else None,
            exc_value=exception,
            exc_traceback=exception.__traceback__ if exception else None,
        )

    def new_client(
        self,
        *,
        token: str | None = None,
        api_url: str | None = None,
        api_public_url: str | None = None,
        max_retries: int | None = None,
        min_delay_between_retries: timedelta | None = None,
        timeout: timedelta | None = None,
    ) -> ApifyClientAsync:
        """Return a new instance of the Apify API client.

        The `ApifyClientAsync` class is provided by the [apify-client](https://github.com/apify/apify-client-python)
        package, and it is automatically configured using the `APIFY_API_BASE_URL`, `APIFY_API_PUBLIC_BASE_URL` and
        `APIFY_TOKEN` environment variables.

        You can override the token via the available options. That's useful if you want to use the client
        as a different Apify user than the SDK internals are using.

        Args:
            token: The Apify API token.
            api_url: The URL of the Apify API server to which to connect to. Defaults to the `APIFY_API_BASE_URL`
                environment variable.
            api_public_url: The globally accessible URL of the Apify API server, used to build public URLs of resources.
                Defaults to the `APIFY_API_PUBLIC_BASE_URL` environment variable.
            max_retries: How many times to retry a failed request at most.
            min_delay_between_retries: How long will the client wait between retrying requests
                (increases exponentially from this value).
            timeout: Baseline HTTP timeout for medium-duration API operations. The underlying client uses
                separate timeout tiers for short/medium/long/max-duration calls; passing a value here scales
                all four tiers proportionally (short = `timeout / 6`, long = `timeout * 12`,
                max = `timeout * 12`).
        """
        # Forward only the explicitly provided options; omitting the rest lets `ApifyClientAsync` apply its
        # own defaults, so the SDK doesn't have to import and re-pass the client's private default constants.
        client_kwargs: dict[str, Any] = {
            'token': token or self.configuration.token,
            'api_url': api_url or self.configuration.api_base_url,
            'api_public_url': api_public_url or self.configuration.api_public_base_url,
            'compression': 'brotli',
        }
        if max_retries is not None:
            client_kwargs['max_retries'] = max_retries
        if min_delay_between_retries is not None:
            client_kwargs['min_delay_between_retries'] = min_delay_between_retries
        if timeout is not None:
            # `apify-client` v3 splits the timeout into four tiers; scale them from the single baseline,
            # mirroring the client's default ratios (medium = baseline, short = baseline / 6,
            # long = max = baseline * 12).
            client_kwargs['timeout_short'] = timeout / 6
            client_kwargs['timeout_medium'] = timeout
            client_kwargs['timeout_long'] = timeout * 12
            client_kwargs['timeout_max'] = timeout * 12

        return ApifyClientAsync(**client_kwargs)

    @_ensure_context
    async def open_dataset(
        self,
        *,
        id: str | None = None,
        alias: str | None = None,
        name: str | None = None,
        force_cloud: bool = False,
    ) -> Dataset:
        """Open a dataset.

        Datasets are used to store structured data where each object stored has the same attributes, such as online
        store products or real estate offers. The actual data is stored either on the local filesystem or in
        the Apify cloud.

        Args:
            id: The ID of the dataset to open. If provided, searches for existing dataset by ID.
                Mutually exclusive with name and alias.
            name: The name of the dataset to open (global scope, persists across runs).
                Mutually exclusive with id and alias.
            alias: The alias of the dataset to open (run scope, creates unnamed storage).
                Mutually exclusive with id and name.
            force_cloud: If set to `True` then the Apify cloud storage is always used. This way it is possible
                to combine local and cloud storage.

        Returns:
            An instance of the `Dataset` class for the given ID or name.
        """
        return await Dataset.open(
            id=id,
            name=name,
            alias=alias,
            storage_client=self._storage_client.get_suitable_storage_client(force_cloud=force_cloud),
        )

    @_ensure_context
    async def open_key_value_store(
        self,
        *,
        id: str | None = None,
        alias: str | None = None,
        name: str | None = None,
        force_cloud: bool = False,
    ) -> KeyValueStore:
        """Open a key-value store.

        Key-value stores are used to store records or files, along with their MIME content type. The records are stored
        and retrieved using a unique key. The actual data is stored either on a local filesystem or in the Apify cloud.

        Args:
            id: The ID of the KVS to open. If provided, searches for existing KVS by ID.
                Mutually exclusive with name and alias.
            name: The name of the KVS to open (global scope, persists across runs).
                Mutually exclusive with id and alias.
            alias: The alias of the KVS to open (run scope, creates unnamed storage).
                Mutually exclusive with id and name.
            force_cloud: If set to `True` then the Apify cloud storage is always used. This way it is possible
                to combine local and cloud storage.

        Returns:
            An instance of the `KeyValueStore` class for the given ID or name.
        """
        return await KeyValueStore.open(
            id=id,
            name=name,
            alias=alias,
            storage_client=self._storage_client.get_suitable_storage_client(force_cloud=force_cloud),
        )

    @_ensure_context
    async def open_request_queue(
        self,
        *,
        id: str | None = None,
        alias: str | None = None,
        name: str | None = None,
        force_cloud: bool = False,
    ) -> RequestQueue:
        """Open a request queue.

        Request queue represents a queue of URLs to crawl, which is stored either on local filesystem or in
        the Apify cloud. The queue is used for deep crawling of websites, where you start with several URLs and then
        recursively follow links to other pages. The data structure supports both breadth-first and depth-first
        crawling orders.

        Args:
            id: The ID of the RQ to open. If provided, searches for existing RQ by ID.
                Mutually exclusive with name and alias.
            name: The name of the RQ to open (global scope, persists across runs).
                Mutually exclusive with id and alias.
            alias: The alias of the RQ to open (run scope, creates unnamed storage).
                Mutually exclusive with id and name.
            force_cloud: If set to `True` then the Apify cloud storage is always used. This way it is possible
                to combine local and cloud storage.

        Returns:
            An instance of the `RequestQueue` class for the given ID or name.
        """
        return await RequestQueue.open(
            id=id,
            name=name,
            alias=alias,
            storage_client=self._storage_client.get_suitable_storage_client(force_cloud=force_cloud),
        )

    @_ensure_context
    async def push_data(self, data: dict | list[dict], *, charged_event_name: str | None = None) -> ChargeResult:
        """Store an object or a list of objects to the default dataset of the current Actor run.

        Args:
            data: The data to push to the default dataset.
            charged_event_name: If provided and if the Actor uses the pay-per-event pricing model,
                the method will attempt to charge for the event for each pushed item. Not supported in multi-tenant
                Server Actor runs, which charge per request with `Actor.charge()`.
        """
        if charged_event_name and charged_event_name.startswith('apify-'):
            raise ValueError(f'Cannot charge for synthetic event "{charged_event_name}" manually')

        if charged_event_name and self._charging_manager_implementation.is_multi_tenant:
            raise ValueError(
                'Charging for pushed items is not supported in a multi-tenant Server Actor run - use '
                'Actor.charge() with the `request_id` of the incoming request instead.'
            )

        charging_manager = self.get_charging_manager()

        if not data:
            charged_event_name = charged_event_name or DEFAULT_DATASET_ITEM_EVENT
            charge_limit_reached = charging_manager.is_event_charge_limit_reached(charged_event_name)

            return ChargeResult(
                event_charge_limit_reached=charge_limit_reached,
                charged_count=0,
                chargeable_within_limit=charging_manager.compute_chargeable(),
            )

        data = data if isinstance(data, list) else [data]

        dataset = await self.open_dataset()

        # The whole push + charge sequence has to stay under the charge lock, so that a concurrent push cannot
        # charge in between the limit reservation below and the charge that acts on it. Runs that charge nothing
        # skip the lock and push concurrently.
        async with charge_lock_if_charging():
            # Synthetic events are handled within dataset.push_data, only get data for `ChargeResult`.
            if charged_event_name is None:
                chargeable = charging_manager.calculate_max_event_charge_count_within_limit(DEFAULT_DATASET_ITEM_EVENT)
                before = charging_manager.get_charged_event_count(DEFAULT_DATASET_ITEM_EVENT)
                await dataset.push_data(data)
                after = charging_manager.get_charged_event_count(DEFAULT_DATASET_ITEM_EVENT)
                pushed_count = after - before
                return ChargeResult(
                    event_charge_limit_reached=charging_manager.is_event_charge_limit_reached(
                        DEFAULT_DATASET_ITEM_EVENT
                    ),
                    charged_count=pushed_count if chargeable is None else min(pushed_count, chargeable),
                    chargeable_within_limit=charging_manager.compute_chargeable(),
                )

            pushed_items_count = charging_manager.compute_push_data_limit(
                items_count=len(data),
                event_name=charged_event_name,
                is_default_dataset=True,
            )

            if pushed_items_count < len(data):
                await dataset.push_data(data[:pushed_items_count])
            elif pushed_items_count > 0:
                await dataset.push_data(data)

            # Only charge explicit events; synthetic events will be processed within the client.
            return await charging_manager.charge(
                event_name=charged_event_name,
                count=pushed_items_count,
            )

    @_ensure_context
    async def get_input(self) -> Any:
        """Get the Actor input value from the default key-value store associated with the current Actor run.

        The input is the deserialized contents of the input record (the `INPUT` key by default), so it is typically
        a `dict` keyed by the fields declared in the Actor's input schema. Any secret input fields are decrypted to
        plaintext before being returned.

        When running locally, the input may instead be a `<input_key>` or `<input_key>.json` file in the current
        working directory. A storage client that doesn't read the default key-value store's directory under the
        storage directory (e.g. in-memory storage) also gets the file `apify run` writes there. The input must be in
        exactly one place. The `.json` file is parsed as JSON; the bare file is parsed as JSON when it is valid JSON,
        and returned as `bytes` otherwise.

        Returns:
            The Actor input, usually a `dict` of input fields, or `None` if the Actor has no input.

        Raises:
            RuntimeError: If the input is found in more than one place: both `<input_key>` and `<input_key>.json` in
                one directory, or in the default key-value store and in the working directory.
            ValueError: If the `<input_key>.json` file is not valid JSON.
        """
        input_key = self.configuration.input_key
        key_value_store = await self.open_key_value_store()
        input_value = await key_value_store.get_value(input_key)
        if not self.is_at_home():
            store_has_input = input_value is not None or await key_value_store.record_exists(input_key)
            input_path = None
            # Under the file-system storage client the record *is* the store directory's file, so don't read it twice.
            if not store_has_input:
                # Mirrors apify-cli's `getLocalKeyValueStorePath`, which is where `apify run` writes the input.
                default_kvs_dir = (
                    Path(self.configuration.storage_dir)
                    / 'key_value_stores'
                    / (self.configuration.default_key_value_store_id or 'default')
                )
                input_path = await self._find_input_file(
                    input_key, default_kvs_dir, 'default key-value store directory'
                )

            cwd_input_path = await self._find_input_file(input_key, Path.cwd(), 'working directory')
            if cwd_input_path is not None:
                if store_has_input or input_path is not None:
                    raise RuntimeError(
                        f'Found the input both in the default key-value store and in a "{input_key}" or '
                        f'"{input_key}.json" file in the working directory. Keep only one of them.'
                    )
                input_path = cwd_input_path

            if input_path is not None:
                input_value = await self._read_input_file(input_path, input_key)

        input_secrets_private_key = self.configuration.input_secrets_private_key_file
        input_secrets_key_passphrase = self.configuration.input_secrets_private_key_passphrase
        if input_secrets_private_key and input_secrets_key_passphrase:
            private_key = load_private_key(
                input_secrets_private_key,
                input_secrets_key_passphrase,
            )
            input_value = decrypt_input_secrets(private_key, input_value)

        return input_value

    @_ensure_context
    async def get_value(self, key: str, *, default_value: Any = None) -> Any:
        """Get a value from the default key-value store associated with the current Actor run.

        Args:
            key: The key of the record which to retrieve.
            default_value: Default value returned in case the record does not exist.
        """
        key_value_store = await self.open_key_value_store()
        return await key_value_store.get_value(key, default_value)

    @_ensure_context
    async def set_value(
        self,
        key: str,
        value: Any,
        *,
        content_type: str | None = None,
    ) -> None:
        """Set or delete a value in the default key-value store associated with the current Actor run.

        Args:
            key: The key of the record which to set.
            value: The value of the record which to set, or None, if the record should be deleted.
            content_type: The content type which should be set to the value.
        """
        key_value_store = await self.open_key_value_store()
        return await key_value_store.set_value(key, value, content_type=content_type)

    @_ensure_context
    def get_charging_manager(self) -> ChargingManager:
        """Retrieve the charging manager to access granular pricing information."""
        return self._charging_manager_implementation

    @overload
    async def charge(self, event_name: str, *, count: int = 1, idempotency_key: str | None = None) -> ChargeResult: ...
    @overload
    async def charge(
        self, event_name: str, *, count: int = 1, idempotency_key: str | None = None, request_id: str
    ) -> ChargeResult: ...

    @_ensure_context
    async def charge(
        self,
        event_name: str,
        *,
        count: int = 1,
        idempotency_key: str | None = None,
        request_id: str | None = None,
    ) -> ChargeResult:
        """Charge for a specified number of events - sub-operations of the Actor.

        This is relevant only for the pay-per-event pricing model.

        When `count` exceeds the remaining budget, `charged_count` reports only the events that fit. On the platform,
        the API receives the full `count` of a priced event and bills events only up to the run's maximum total charge,
        then terminates the run.

        Args:
            event_name: Name of the event to be charged for.
            count: Number of events to charge for.
            idempotency_key: A unique key preventing a retried operation from being charged for twice. A repeat
                under the same key within three minutes is not sent to the API and reports the `charged_count` of
                the original call, or zero if it names a different event. Like the platform, the key is forgotten
                afterwards. In a multi-tenant Server Actor run, every call is sent and the platform deduplicates it.
                The key is scoped to the whole run there, so a key reused by another caller charges only the first
                one - derive it from `request_id`.
            request_id: ID of the Server Actor request being charged, taken from the `X-Actor-Request-ID` header of
                the incoming request. Required in multi-tenant Server Actor runs, where it maps the charge to the
                caller's account instead of the account that started the run. Ignored elsewhere.
        """
        # The implementation's `charge()` acquires charge_lock internally and, unlike the public overloads, takes the
        # `None` default of `request_id`.
        return await self._charging_manager_implementation.charge(
            event_name, count=count, idempotency_key=idempotency_key, request_id=request_id
        )

    @overload
    def on(
        self, event_name: Literal[Event.PERSIST_STATE], listener: EventListener[EventPersistStateData]
    ) -> EventListener[EventPersistStateData]: ...
    @overload
    def on(
        self, event_name: Literal[Event.SYSTEM_INFO], listener: EventListener[EventSystemInfoData]
    ) -> EventListener[EventSystemInfoData]: ...
    @overload
    def on(
        self, event_name: Literal[Event.MIGRATING], listener: EventListener[EventMigratingData]
    ) -> EventListener[EventMigratingData]: ...
    @overload
    def on(
        self, event_name: Literal[Event.ABORTING], listener: EventListener[EventAbortingData]
    ) -> EventListener[EventAbortingData]: ...
    @overload
    def on(
        self, event_name: Literal[Event.EXIT], listener: EventListener[EventExitData]
    ) -> EventListener[EventExitData]: ...
    @overload
    def on(self, event_name: Event, listener: EventListener[None]) -> EventListener[Any]: ...

    @_ensure_context
    def on(self, event_name: Event, listener: EventListener[Any]) -> EventListener[Any]:
        """Add an event listener to the Actor's event manager.

        The following events can be emitted:

        - `Event.SYSTEM_INFO`: Emitted every minute; the event data contains information about the Actor's resource
          usage.

        - `Event.MIGRATING`: Emitted when the Actor on the Apify platform is about to be migrated to another worker
          server. Use this event to persist the Actor's state and gracefully stop in-progress tasks, preventing
          disruption.

        - `Event.PERSIST_STATE`: Emitted regularly (default: 60 seconds) to notify the Actor to persist its state,
          preventing work repetition after a restart. This event is emitted together with the `MIGRATING` event, where
          the `isMigrating` flag in the event data is `True`; otherwise, the flag is `False`. This event is for
          convenience; the same effect can be achieved by setting an interval and listening for the `MIGRATING` event.

        - `Event.ABORTING`: Emitted when a user aborts an Actor run on the Apify platform, allowing the Actor time
          to clean up its state if the abort is graceful.

        Args:
            event_name: The Actor event to listen for.
            listener: The function to be called when the event is emitted (can be async).
        """
        self.event_manager.on(event=event_name, listener=listener)
        return listener

    @overload
    def off(self, event_name: Literal[Event.PERSIST_STATE], listener: EventListener[EventPersistStateData]) -> None: ...
    @overload
    def off(self, event_name: Literal[Event.SYSTEM_INFO], listener: EventListener[EventSystemInfoData]) -> None: ...
    @overload
    def off(self, event_name: Literal[Event.MIGRATING], listener: EventListener[EventMigratingData]) -> None: ...
    @overload
    def off(self, event_name: Literal[Event.ABORTING], listener: EventListener[EventAbortingData]) -> None: ...
    @overload
    def off(self, event_name: Literal[Event.EXIT], listener: EventListener[EventExitData]) -> None: ...
    @overload
    def off(self, event_name: Event, listener: EventListener[None]) -> None: ...

    @_ensure_context
    def off(self, event_name: Event, listener: Callable | None = None) -> None:
        """Remove a listener, or all listeners, from an Actor event.

        Args:
            event_name: The Actor event for which to remove listeners.
            listener: The listener which is supposed to be removed. If not passed, all listeners of this event
                are removed.
        """
        self.event_manager.off(event=event_name, listener=listener)

    def is_at_home(self) -> bool:
        """Return `True` when the Actor is running on the Apify platform, and `False` otherwise (e.g. local run)."""
        return self.configuration.is_at_home

    @_ensure_context
    def get_env(self) -> dict:
        """Return a dictionary with information parsed from all the `APIFY_XXX` environment variables.

        Deprecated. Read `Actor.configuration` instead, or `os.environ` for variables it does not expose.
        Will be removed in version 5.0.0.

        For a list of all the environment variables, see the
        [Actor documentation](https://docs.apify.com/actors/development/environment-variables). If some variables
        are not defined or are invalid, the corresponding value in the resulting dictionary will be None.
        """
        warnings.warn(
            '`Actor.get_env()` is deprecated and will be removed in version 5.0.0. Read `Actor.configuration` '
            'instead, or `os.environ` for variables it does not expose.',
            FutureWarning,
            # The `ensure_context` wrapper sits between this method and the caller.
            stacklevel=3,
        )

        config = dict[str, Any]()
        for field_name, field in Configuration.model_fields.items():
            if field.deprecated:
                continue

            if field.alias:
                aliases = [field.alias]
            elif isinstance(field.validation_alias, str):
                aliases = [field.validation_alias]
            elif isinstance(field.validation_alias, AliasChoices):
                aliases = cast('list[str]', field.validation_alias.choices)
            else:
                aliases = [field_name]

            for alias in aliases:
                config[alias] = getattr(self.configuration, field_name)

        env_vars = {env_var.value.lower(): env_var.name.lower() for env_var in [*ActorEnvVars, *ApifyEnvVars]}
        return {option_name: config[env_var] for env_var, option_name in env_vars.items() if env_var in config}

    @_ensure_context
    async def start(
        self,
        actor_id: str,
        run_input: RunInput | None = None,
        *,
        token: str | None = None,
        content_type: str | None = None,
        build: str | None = None,
        max_items: int | None = None,
        max_total_charge_usd: Decimal | None = None,
        restart_on_error: bool | None = None,
        memory_mbytes: int | None = None,
        timeout: timedelta | Literal['inherit'] | None = None,
        force_permission_level: ActorPermissionLevel | None = None,
        webhooks: list[Webhook] | None = None,
        run_name: str | None = None,
        abort_with_parent: bool | None = None,
        wait_for_resources: bool | timedelta = False,
    ) -> Run:
        """Run an Actor on the Apify platform.

        Unlike `Actor.call`, this method just starts the run without waiting for finish. To wait for the run to
        finish, use `Actor.call` instead.

        Args:
            actor_id: The ID of the Actor to be run.
            run_input: The input to pass to the Actor run. A `dict`, or a list or tuple of `dict`s, is serialized to
                JSON. Bytes, a string, and a stream such as an open file are sent as they are, typically with a
                `content_type`.
            token: The Apify API token to use for this request (defaults to the `APIFY_TOKEN` environment variable).
            content_type: The content type of the input.
            build: Specifies the Actor build to run. It can be either a build tag or build number. By default,
                the run uses the build specified in the default run configuration for the Actor (typically latest).
            max_items: Deprecated, use `max_total_charge_usd` instead. Will be removed in version 5.0.0. Works only with
                legacy pay-per-result Actors.
            max_total_charge_usd: A limit on the total charged amount, in USD. Once the run exceeds it, the platform
                aborts the run, which takes a few seconds, so the final charge can slightly overshoot the limit.
            restart_on_error: If true, the Actor run process will be restarted whenever it exits with
                a non-zero status code.
            memory_mbytes: Memory limit for the run, in megabytes. By default, the run uses a memory limit specified
                in the default run configuration for the Actor.
            timeout: Optional timeout for the run. By default, the run uses timeout specified in
                the default run configuration for the Actor. Using `inherit` will set timeout of the other Actor
                to the time remaining from this Actor timeout.
            force_permission_level: Override the Actor's permissions for this run. If not set, the Actor will run
                with permissions configured in the Actor settings.
            webhooks: Optional ad-hoc webhooks (https://docs.apify.com/webhooks/ad-hoc-webhooks) associated with
                the Actor run which can be used to receive a notification, e.g. when the Actor finished or failed.
                If you already have a webhook set up for the Actor or task, you do not have to add it again here.
            run_name: Optional name of the child run, unique within this Actor run. Every child run is recorded in the
                child run registry, and a later call with the same name returns the run recorded under it, also after a
                migration, reboot or resurrection of this Actor. The recorded run is returned in whatever status it is
                in, and a new run is started only when nothing is recorded under the name, or the recorded run no longer
                exists. Using `run_name` for a different Actor, task, input, `build`, `force_permission_level` or
                `webhooks` raises a `ValueError`. An input that is not sent as JSON is not checked, and a warning is
                logged. With `Configuration.auto_memoize_child_runs`, a call without `run_name` gets an implicit run
                name derived from these same values, so an identical call returns the recorded run, and an input that is
                not sent as JSON raises a `TypeError`. `run_name` must have 1 to 63 ASCII letters, digits, hyphens or
                underscores, or it raises a `ValueError`. It also raises a `ValueError` with child run tracking off.
                Named child runs are experimental, so their behavior and interface may change in future versions.
            abort_with_parent: If true, the child run is gracefully aborted when this Actor run receives the `ABORTING`
                event, or exits with any exit code (`Actor.exit()`, `Actor.fail()`, or leaving `async with Actor`, also
                with an exception), also after a migration, reboot or resurrection. A forced abort, a timeout, an
                out-of-memory kill, a process that ends without `Actor.exit()` or the exit after `Actor.reboot()` or
                `Actor.metamorph()` leaves the child running, and so does a child resurrected outside these methods,
                e.g. with `client.resurrect()`, since its recorded status stays terminal. For a call with a `run_name`
                that returns a recorded run, `True` and `False` replace the recorded value and `None` keeps it. Once the
                child runs are being aborted, a call with it raises a `RuntimeError` instead of starting a new run or
                returning a recorded active run that is not marked yet. It needs child run tracking and cannot be
                combined with a custom `token`.
            wait_for_resources: Whether to retry the start while the account lacks the memory or a concurrent-run slot
                for the run. The start is retried every 10 seconds. `True` retries until the run starts, and a
                `timedelta` stops that long after the first rejection and raises the last error. A run that asks for
                more memory than the account has in total never starts, so `True` retries it forever. A streamed
                `run_input` that cannot be rewound, such as a generator, is sent only once, so its start is not retried.
                It has no effect on a call that returns a recorded run. Nothing is recorded while the start is retried.
                With child run tracking on, once this Actor run is being aborted or is exiting, a start that waits for
                resources raises a `RuntimeError`.

        Returns:
            Info about the started Actor run
        """
        self._check_child_run_options(run_name=run_name, abort_with_parent=abort_with_parent, token=token)

        if run_name is not None or self.configuration.auto_memoize_child_runs:
            _warn_child_runs_experimental()

        if max_items is not None:
            _warn_max_items_deprecated()

        client = self.new_client(token=token) if token else self.apify_client
        client_webhooks = to_client_representations(webhooks)

        actor_client = client.actor(actor_id)
        sent_input, wait_for_resources = resendable_run_input(run_input, wait_for_resources=wait_for_resources)
        run, _, _ = await self._start_child_run(
            run_name=run_name,
            client=client,
            timeout=timeout,
            start_run=partial(
                actor_client.start,
                run_input=sent_input,
                content_type=content_type,
                build=build,
                max_items=max_items,
                max_total_charge_usd=max_total_charge_usd,
                restart_on_error=restart_on_error,
                memory_mbytes=memory_mbytes,
                force_permission_level=force_permission_level,
                webhooks=client_webhooks,
            ),
            actor_id=actor_id,
            run_input=run_input,
            content_type=content_type,
            options=checksum_run_options(
                build=build,
                force_permission_level=force_permission_level,
                webhooks=client_webhooks,
            ),
            abort_with_parent=abort_with_parent,
            wait_for_resources=wait_for_resources,
        )
        return run

    @_ensure_context
    async def abort(
        self,
        run_id: str,
        *,
        token: str | None = None,
        status_message: str | None = None,
        gracefully: bool | None = None,
    ) -> Run:
        """Abort given Actor run on the Apify platform using the current user account.

        The user account is determined by the `APIFY_TOKEN` environment variable.

        Args:
            run_id: The ID of the Actor run to be aborted.
            token: The Apify API token to use for this request (defaults to the `APIFY_TOKEN` environment variable).
            status_message: Status message of the Actor to be set on the platform.
            gracefully: If True, the Actor run will abort gracefully. It will send `aborting` and `persistState`
                events into the run and force-stop the run after 30 seconds. It is helpful in cases where you plan
                to resurrect the run later.

        Returns:
            Info about the aborted Actor run.
        """
        client = self.new_client(token=token) if token else self.apify_client
        run_client = client.run(run_id)

        if status_message:
            await run_client.update(status_message=status_message)

        run = await run_client.abort(gracefully=gracefully)

        if run is None:
            raise RuntimeError(f'Failed to abort Actor run with ID "{run_id}".')

        return run

    @_ensure_context
    async def resurrect(
        self,
        run_id: str,
        *,
        token: str | None = None,
        build: str | None = None,
        memory_mbytes: int | None = None,
        timeout: timedelta | Literal['inherit'] | None = None,
        max_items: int | None = None,
        max_total_charge_usd: Decimal | None = None,
        restart_on_error: bool | None = None,
    ) -> Run:
        """Resurrect a finished Actor run on the Apify platform.

        Only finished runs, i.e. runs with status SUCCEEDED, FAILED, ABORTED and TIMED-OUT, can be resurrected. The run
        status is set back to RUNNING and its container is restarted with the same default storages.

        Args:
            run_id: The ID of the Actor run to be resurrected.
            token: The Apify API token to use for this request (defaults to the `APIFY_TOKEN` environment variable).
            build: Which Actor build the resurrected run should use. It can be either a build tag or build number. By
                default, the resurrected run uses the same build as before.
            memory_mbytes: New memory limit for the resurrected run, in megabytes. By default, the resurrected run uses
                the same memory limit as before.
            timeout: New timeout for the resurrected run. By default, the resurrected run uses the same timeout as
                before. Using `inherit` will set timeout of the resurrected run to the time remaining from this Actor
                timeout.
            max_items: Deprecated, use `max_total_charge_usd` instead. Will be removed in version 5.0.0. Works only with
                legacy pay-per-result Actors. By default, the resurrected run uses the same limit as before. The limit
                can only be increased.
            max_total_charge_usd: A limit on the total charged amount of the resurrected run, in USD. Once the run
                exceeds it, the platform aborts the run, which takes a few seconds, so the final charge can slightly
                overshoot the limit. By default, the resurrected run uses the same limit as before. The limit can only
                be increased.
            restart_on_error: If true, the resurrected run process will be restarted whenever it exits with a non-zero
                status code. By default, the resurrected run uses the same setting as before.

        Returns:
            Info about the resurrected Actor run.
        """
        if max_items is not None:
            _warn_max_items_deprecated()

        client = self.new_client(token=token) if token else self.apify_client

        return await client.run(run_id).resurrect(
            build=build,
            memory_mbytes=memory_mbytes,
            run_timeout=self._resolve_run_timeout(timeout),
            max_items=max_items,
            max_total_charge_usd=max_total_charge_usd,
            restart_on_error=restart_on_error,
        )

    @_ensure_context
    async def call(
        self,
        actor_id: str,
        run_input: RunInput | None = None,
        *,
        token: str | None = None,
        content_type: str | None = None,
        build: str | None = None,
        max_items: int | None = None,
        max_total_charge_usd: Decimal | None = None,
        restart_on_error: bool | None = None,
        memory_mbytes: int | None = None,
        timeout: timedelta | Literal['inherit'] | None = None,
        force_permission_level: ActorPermissionLevel | None = None,
        webhooks: list[Webhook] | None = None,
        wait: timedelta | None = None,
        logger: logging.Logger | Literal['default'] | None = 'default',
        run_name: str | None = None,
        abort_with_parent: bool | None = None,
        wait_for_resources: bool | timedelta = False,
    ) -> Run:
        """Start an Actor on the Apify Platform and wait for it to finish before returning.

        It waits indefinitely, unless the wait argument is provided.

        Args:
            actor_id: The ID of the Actor to be run.
            run_input: The input to pass to the Actor run. A `dict`, or a list or tuple of `dict`s, is serialized to
                JSON. Bytes, a string, and a stream such as an open file are sent as they are, typically with a
                `content_type`.
            token: The Apify API token to use for this request (defaults to the `APIFY_TOKEN` environment variable).
            content_type: The content type of the input.
            build: Specifies the Actor build to run. It can be either a build tag or build number. By default,
                the run uses the build specified in the default run configuration for the Actor (typically latest).
            max_items: Deprecated, use `max_total_charge_usd` instead. Will be removed in version 5.0.0. Works only with
                legacy pay-per-result Actors.
            max_total_charge_usd: A limit on the total charged amount, in USD. Once the run exceeds it, the platform
                aborts the run, which takes a few seconds, so the final charge can slightly overshoot the limit.
            restart_on_error: If true, the Actor run process will be restarted whenever it exits with
                a non-zero status code.
            memory_mbytes: Memory limit for the run, in megabytes. By default, the run uses a memory limit specified
                in the default run configuration for the Actor.
            timeout: Optional timeout for the run. By default, the run uses timeout specified in
                the default run configuration for the Actor. Using `inherit` will set timeout of the other Actor
                to the time remaining from this Actor timeout.
            force_permission_level: Override the Actor's permissions for this run. If not set, the Actor will run
                with permissions configured in the Actor settings.
            webhooks: Optional webhooks (https://docs.apify.com/webhooks) associated with the Actor run, which can
                be used to receive a notification, e.g. when the Actor finished or failed. If you already have
                a webhook set up for the Actor, you do not have to add it again here.
            wait: The maximum time the server waits for the run to finish. If not provided, waits indefinitely.
            logger: Logger used to redirect logs from the Actor run. Using "default" literal means that a predefined
                default logger will be used. Setting `None` will disable any log propagation. Passing custom logger
                will redirect logs to the provided logger. The timestamp of the last redirected log message is recorded
                with the run in the child run registry, and a later call that returns the recorded run, e.g. after
                a migration, continues the redirect 1 ms after it. A recorded run whose log was not redirected yet gets
                its whole log redirected. That also holds for a recorded run that is already finished, unless its log
                was redirected up to its end.
            run_name: Optional name of the child run, unique within this Actor run. Every child run is recorded in the
                child run registry, and a later call with the same name returns the run recorded under it, also after a
                migration, reboot or resurrection of this Actor. The recorded run is returned in whatever status it is
                in, and a new run is started only when nothing is recorded under the name, or the recorded run no longer
                exists. Using `run_name` for a different Actor, task, input, `build`, `force_permission_level` or
                `webhooks` raises a `ValueError`. An input that is not sent as JSON is not checked, and a warning is
                logged. With `Configuration.auto_memoize_child_runs`, a call without `run_name` gets an implicit run
                name derived from these same values, so an identical call returns the recorded run, and an input that is
                not sent as JSON raises a `TypeError`. `run_name` must have 1 to 63 ASCII letters, digits, hyphens or
                underscores, or it raises a `ValueError`. It also raises a `ValueError` with child run tracking off.
                Named child runs are experimental, so their behavior and interface may change in future versions.
            abort_with_parent: If true, the child run is gracefully aborted when this Actor run receives the `ABORTING`
                event, or exits with any exit code (`Actor.exit()`, `Actor.fail()`, or leaving `async with Actor`, also
                with an exception), also after a migration, reboot or resurrection. A forced abort, a timeout, an
                out-of-memory kill, a process that ends without `Actor.exit()` or the exit after `Actor.reboot()` or
                `Actor.metamorph()` leaves the child running, and so does a child resurrected outside these methods,
                e.g. with `client.resurrect()`, since its recorded status stays terminal. For a call with a `run_name`
                that returns a recorded run, `True` and `False` replace the recorded value and `None` keeps it. Once the
                child runs are being aborted, a call with it raises a `RuntimeError` instead of starting a new run or
                returning a recorded active run that is not marked yet. It needs child run tracking and cannot be
                combined with a custom `token`.
            wait_for_resources: Whether to retry the start while the account lacks the memory or a concurrent-run slot
                for the run. The start is retried every 10 seconds. `True` retries until the run starts, and a
                `timedelta` stops that long after the first rejection and raises the last error. A run that asks for
                more memory than the account has in total never starts, so `True` retries it forever. A streamed
                `run_input` that cannot be rewound, such as a generator, is sent only once, so its start is not retried.
                It has no effect on a call that returns a recorded run. Nothing is recorded while the start is retried.
                With child run tracking on, once this Actor run is being aborted or is exiting, a start that waits for
                resources raises a `RuntimeError`.

        Returns:
            Info about the started Actor run.
        """
        self._check_child_run_options(run_name=run_name, abort_with_parent=abort_with_parent, token=token)

        if run_name is not None or self.configuration.auto_memoize_child_runs:
            _warn_child_runs_experimental()

        if max_items is not None:
            _warn_max_items_deprecated()

        client = self.new_client(token=token) if token else self.apify_client
        client_webhooks = to_client_representations(webhooks)

        actor_client = client.actor(actor_id)
        sent_input, wait_for_resources = resendable_run_input(run_input, wait_for_resources=wait_for_resources)
        started_run, key, _ = await self._start_child_run(
            run_name=run_name,
            client=client,
            timeout=timeout,
            start_run=partial(
                actor_client.start,
                run_input=sent_input,
                content_type=content_type,
                build=build,
                max_items=max_items,
                max_total_charge_usd=max_total_charge_usd,
                restart_on_error=restart_on_error,
                memory_mbytes=memory_mbytes,
                force_permission_level=force_permission_level,
                webhooks=client_webhooks,
                # A request that times out is retried, and a retried start request can start a second run.
                timeout='no_timeout',
            ),
            actor_id=actor_id,
            run_input=run_input,
            content_type=content_type,
            options=checksum_run_options(
                build=build,
                force_permission_level=force_permission_level,
                webhooks=client_webhooks,
            ),
            abort_with_parent=abort_with_parent,
            wait_for_resources=wait_for_resources,
        )
        run = await self._wait_for_child_run(key, client.run(started_run.id), started_run, wait=wait, logger=logger)

        if run is None:
            raise RuntimeError(f'Failed to call Actor with ID "{actor_id}".')

        return run

    def _check_child_run_options(
        self, *, run_name: str | None, abort_with_parent: bool | None, token: str | None
    ) -> None:
        """Validate the child run options of `start`, `call`, `start_task` and `call_task`.

        Raises:
            ValueError: If `run_name` has an invalid format, an option needs child run tracking and it is off, or
                `abort_with_parent` comes with a `token`.
        """
        if run_name is not None and not RUN_NAME_PATTERN.fullmatch(run_name):
            raise ValueError(
                f'`run_name` must have 1 to 63 ASCII letters, digits, hyphens or underscores, got {run_name!r}.'
            )
        if not self._child_run_registry.is_enabled and (run_name is not None or abort_with_parent):
            raise ValueError(
                '`run_name` and `abort_with_parent` need child run tracking, which is turned off with '
                '`track_child_runs=False`.'
            )
        if abort_with_parent and token is not None:
            # Tokens are not stored, so a later process of this Actor run could not abort the run.
            raise ValueError('`abort_with_parent` cannot be combined with a custom `token`.')

    async def _start_child_run(
        self,
        *,
        run_name: str | None,
        client: ApifyClientAsync,
        start_run: Callable[..., Awaitable[Run]],
        timeout: timedelta | Literal['inherit'] | None,
        actor_id: str | None = None,
        task_id: str | None = None,
        run_input: Any = None,
        content_type: str | None = None,
        options: dict[str, Any],
        abort_with_parent: bool | None,
        wait_for_resources: bool | timedelta,
    ) -> tuple[Run, str | None, bool]:
        """Start a child run and record it, or return the run recorded under its explicit or implicit run name.

        With `Configuration.auto_memoize_child_runs`, a call without a `run_name` uses the checksum of its request as
        an implicit run name.

        Returns:
            The run, its key in the child run registry (`None` with child run tracking off), and whether it was newly
            started.
        """
        # An invalid timeout raises before any lookup, also for a call that returns a recorded run.
        self._check_run_timeout(timeout)

        def start_run_now() -> Awaitable[Run]:
            # `inherit` gets the time left when the request goes out, after any wait for the concurrency limit or for
            # account resources.
            return start_run(run_timeout=self._resolve_run_timeout(timeout))

        if not self._child_run_registry.is_enabled:
            run = await start_untracked_run(start_run_now, wait_for_resources=wait_for_resources)
            return run, None, True

        is_implicit = run_name is None and self.configuration.auto_memoize_child_runs
        if run_name is None and not is_implicit:
            run, key = await self._child_run_registry.start(
                client=client,
                start_run=start_run_now,
                abort_with_parent=bool(abort_with_parent),
                wait_for_resources=wait_for_resources,
            )
            return run, key, True

        checksum = checksum_request(
            actor_id=actor_id,
            task_id=task_id,
            run_input=run_input,
            content_type=content_type,
            options=options,
            run_name=run_name,
            require_json_input=is_implicit,
        )
        key = implicit_key(checksum) if run_name is None else name_key(run_name)
        run, is_new = await self._child_run_registry.find_or_start(
            key,
            checksum=checksum,
            client=client,
            start_run=start_run_now,
            abort_with_parent=abort_with_parent,
            wait_for_resources=wait_for_resources,
        )
        return run, key, is_new

    async def _abort_child_runs(self) -> None:
        await self._child_run_registry.abort_runs_with_parent(self.apify_client)

    async def _wait_for_child_run(
        self,
        key: str | None,
        run_client: RunClientAsync,
        run: Run,
        *,
        wait: timedelta | None,
        logger: logging.Logger | Literal['default'] | None,
    ) -> Run | None:
        if run.status in TERMINAL_RUN_STATUSES:
            if key is not None:
                await self._redirect_finished_run_log(key, run_client, run, logger=logger)
            return run

        finished_run = await self._wait_for_run(key, run_client, wait=wait, logger=logger)

        if key is not None and finished_run is not None:
            await self._child_run_registry.update(key, finished_run)
        return finished_run

    def _redirect_log_since(self, key: str | None, run_id: str) -> datetime | None:
        """Return the time to redirect the log of a child run from, or `None` for its whole log.

        The log of a run whose log an earlier call redirected, e.g. in an earlier process of this Actor run, continues
        after the last redirected message.
        """
        if key is None:
            return None
        last_redirected_at = self._child_run_registry.last_redirected_log_at(key, run_id)
        if last_redirected_at is None:
            return None
        # Log timestamps have millisecond precision, and `since` includes the messages logged at that time.
        return last_redirected_at + timedelta(milliseconds=1)

    async def _redirect_finished_run_log(
        self,
        key: str,
        run_client: RunClientAsync,
        run: Run,
        *,
        logger: logging.Logger | Literal['default'] | None,
    ) -> None:
        """Redirect to `logger` the part of the log of a finished recorded run that was not redirected yet.

        A run can finish while no process of this Actor run redirects its log, e.g. between an abort of this Actor run
        and its resurrection.
        """
        run_id = run_client.resource_id
        if not logger or run_id is None or run_id in self._runs_with_redirected_log:
            return
        if self._child_run_registry.is_log_redirect_finished(key, run):
            return

        self._runs_with_redirected_log.add(run_id)
        try:
            to_logger = None if logger == 'default' else logger
            since = self._redirect_log_since(key, run_id)
            try:
                streamed_log = await run_client.get_streamed_log(to_logger=to_logger, since=since)
            except Exception:
                self.log.warning('Failed to redirect the log of the run', exc_info=True, extra={'run_id': run_id})
                return

            # The log stream of a finished run ends once it delivered the whole log.
            streaming_task = streamed_log.start()
            try:
                done, _ = await asyncio.wait({streaming_task}, timeout=_FINISHED_RUN_LOG_TIMEOUT.total_seconds())
            finally:
                await streamed_log.stop()
            await self._child_run_registry.record_redirected_log(
                key, run_id, streamed_log.last_redirected_at, finished_run=run if done else None
            )
        finally:
            self._runs_with_redirected_log.discard(run_id)

    async def _wait_for_run(
        self,
        key: str | None,
        run_client: RunClientAsync,
        *,
        wait: timedelta | None,
        logger: logging.Logger | Literal['default'] | None,
    ) -> Run | None:
        """Wait for a run to finish, and redirect its log and status messages to `logger` meanwhile.

        The timestamp of the last redirected log message is recorded with the run under `key` at every
        `PERSIST_STATE` event and when the redirect ends, so that a later call for the same run continues from it.
        """
        run_id = run_client.resource_id
        # A second redirect of the same run, e.g. from a concurrent call under the same `run_name`, would repeat
        # each line of its log.
        if not logger or run_id is None or run_id in self._runs_with_redirected_log:
            return await run_client.wait_for_finish(wait_duration=wait)

        self._runs_with_redirected_log.add(run_id)
        try:
            to_logger = None if logger == 'default' else logger
            since = self._redirect_log_since(key, run_id)
            try:
                status_redirector = await run_client.get_status_message_watcher(to_logger=to_logger)
                streamed_log = await run_client.get_streamed_log(to_logger=to_logger, since=since)
            except Exception:
                # The run is already started, so a failed redirect must not hide it from the caller.
                self.log.warning(
                    'Failed to redirect the log of the run, waiting for the run without it',
                    exc_info=True,
                    extra={'run_id': run_id},
                )
                return await run_client.wait_for_finish(wait_duration=wait)

            redirected_finished_run: Run | None = None

            async def record_redirected_log(_: EventPersistStateData | None = None) -> None:
                if key is not None:
                    await self._child_run_registry.record_redirected_log(
                        key, run_id, streamed_log.last_redirected_at, finished_run=redirected_finished_run
                    )

            # The event is also emitted before a migration and a reboot, after which the redirect cannot record.
            self.event_manager.on(event=Event.PERSIST_STATE, listener=record_redirected_log)
            try:
                async with status_redirector, streamed_log:
                    finished_run = await run_client.wait_for_finish(wait_duration=wait)
                # The log is redirected up to its end only once the redirect of a finished run stopped.
                if finished_run is not None and finished_run.status in TERMINAL_RUN_STATUSES:
                    redirected_finished_run = finished_run
                return finished_run
            finally:
                self.event_manager.off(event=Event.PERSIST_STATE, listener=record_redirected_log)
                await record_redirected_log()
        finally:
            self._runs_with_redirected_log.discard(run_id)

    @_ensure_context
    async def start_task(
        self,
        task_id: str,
        task_input: dict | None = None,
        *,
        build: str | None = None,
        max_items: int | None = None,
        max_total_charge_usd: Decimal | None = None,
        restart_on_error: bool | None = None,
        memory_mbytes: int | None = None,
        timeout: timedelta | Literal['inherit'] | None = None,
        webhooks: list[Webhook] | None = None,
        token: str | None = None,
        run_name: str | None = None,
        abort_with_parent: bool | None = None,
        wait_for_resources: bool | timedelta = False,
    ) -> Run:
        """Start an Actor task on the Apify Platform.

        Unlike `Actor.call_task`, this method just starts the run without waiting for finish. To wait for the run to
        finish, use `Actor.call_task` instead.

        Note that an Actor task is a saved input configuration and options for an Actor. If you want to run an Actor
        directly rather than an Actor task, use `Actor.start`.

        Args:
            task_id: The ID of the Actor task to be run.
            task_input: Overrides the input to pass to the Actor run.
            token: The Apify API token to use for this request (defaults to the `APIFY_TOKEN` environment variable).
            build: Specifies the Actor build to run. It can be either a build tag or build number. By default,
                the run uses the build specified in the default run configuration for the Actor (typically latest).
            max_items: Deprecated, use `max_total_charge_usd` instead. Will be removed in version 5.0.0. Works only with
                legacy pay-per-result Actors.
            max_total_charge_usd: A limit on the total charged amount, in USD. Once the run exceeds it, the platform
                aborts the run, which takes a few seconds, so the final charge can slightly overshoot the limit.
            restart_on_error: If true, the Task run process will be restarted whenever it exits with
                a non-zero status code.
            memory_mbytes: Memory limit for the run, in megabytes. By default, the run uses a memory limit specified
                in the default run configuration for the Actor.
            timeout: Optional timeout for the run. By default, the run uses timeout specified in
                the default run configuration for the Actor. Using `inherit` will set timeout of the other Actor to the
                time remaining from this Actor timeout.
            webhooks: Optional webhooks (https://docs.apify.com/webhooks) associated with the Actor run, which can
                be used to receive a notification, e.g. when the Actor finished or failed. If you already have
                a webhook set up for the Actor, you do not have to add it again here.
            run_name: Optional name of the child run, unique within this Actor run. Every child run is recorded in the
                child run registry, and a later call with the same name returns the run recorded under it, also after a
                migration, reboot or resurrection of this Actor. The recorded run is returned in whatever status it is
                in, and a new run is started only when nothing is recorded under the name, or the recorded run no longer
                exists. Using `run_name` for a different Actor, task, input, `build`, `force_permission_level` or
                `webhooks` raises a `ValueError`. An input that is not sent as JSON is not checked, and a warning is
                logged. With `Configuration.auto_memoize_child_runs`, a call without `run_name` gets an implicit run
                name derived from these same values, so an identical call returns the recorded run, and an input that is
                not sent as JSON raises a `TypeError`. `run_name` must have 1 to 63 ASCII letters, digits, hyphens or
                underscores, or it raises a `ValueError`. It also raises a `ValueError` with child run tracking off.
                Named child runs are experimental, so their behavior and interface may change in future versions.
            abort_with_parent: If true, the child run is gracefully aborted when this Actor run receives the `ABORTING`
                event, or exits with any exit code (`Actor.exit()`, `Actor.fail()`, or leaving `async with Actor`, also
                with an exception), also after a migration, reboot or resurrection. A forced abort, a timeout, an
                out-of-memory kill, a process that ends without `Actor.exit()` or the exit after `Actor.reboot()` or
                `Actor.metamorph()` leaves the child running, and so does a child resurrected outside these methods,
                e.g. with `client.resurrect()`, since its recorded status stays terminal. For a call with a `run_name`
                that returns a recorded run, `True` and `False` replace the recorded value and `None` keeps it. Once the
                child runs are being aborted, a call with it raises a `RuntimeError` instead of starting a new run or
                returning a recorded active run that is not marked yet. It needs child run tracking and cannot be
                combined with a custom `token`.
            wait_for_resources: Whether to retry the start while the account lacks the memory or a concurrent-run slot
                for the run. The start is retried every 10 seconds. `True` retries until the run starts, and a
                `timedelta` stops that long after the first rejection and raises the last error. A run that asks for
                more memory than the account has in total never starts, so `True` retries it forever. It has no effect
                on a call that returns a recorded run. Nothing is recorded while the start is retried. With child run
                tracking on, once this Actor run is being aborted or is exiting, a start that waits for resources raises
                a `RuntimeError`.

        Returns:
            Info about the started Actor run.
        """
        self._check_child_run_options(run_name=run_name, abort_with_parent=abort_with_parent, token=token)

        if run_name is not None or self.configuration.auto_memoize_child_runs:
            _warn_child_runs_experimental()

        if max_items is not None:
            _warn_max_items_deprecated()

        client = self.new_client(token=token) if token else self.apify_client
        client_webhooks = to_client_representations(webhooks)

        task_client = client.task(task_id)
        run, _, _ = await self._start_child_run(
            run_name=run_name,
            client=client,
            timeout=timeout,
            start_run=partial(
                task_client.start,
                task_input=task_input,
                build=build,
                max_items=max_items,
                max_total_charge_usd=max_total_charge_usd,
                restart_on_error=restart_on_error,
                memory_mbytes=memory_mbytes,
                webhooks=client_webhooks,
            ),
            task_id=task_id,
            run_input=task_input,
            options=checksum_run_options(build=build, webhooks=client_webhooks),
            abort_with_parent=abort_with_parent,
            wait_for_resources=wait_for_resources,
        )
        return run

    @_ensure_context
    async def call_task(
        self,
        task_id: str,
        task_input: dict | None = None,
        *,
        build: str | None = None,
        max_items: int | None = None,
        max_total_charge_usd: Decimal | None = None,
        restart_on_error: bool | None = None,
        memory_mbytes: int | None = None,
        timeout: timedelta | Literal['inherit'] | None = None,
        webhooks: list[Webhook] | None = None,
        wait: timedelta | None = None,
        logger: logging.Logger | Literal['default'] | None = 'default',
        token: str | None = None,
        run_name: str | None = None,
        abort_with_parent: bool | None = None,
        wait_for_resources: bool | timedelta = False,
    ) -> Run:
        """Start an Actor task on the Apify Platform and wait for it to finish before returning.

        It waits indefinitely, unless the wait argument is provided.

        Note that an Actor task is a saved input configuration and options for an Actor. If you want to run an Actor
        directly rather than an Actor task, please use the `Actor.call`

        Args:
            task_id: The ID of the Actor task to be run.
            task_input: Overrides the input to pass to the Actor run.
            token: The Apify API token to use for this request (defaults to the `APIFY_TOKEN` environment variable).
            build: Specifies the Actor build to run. It can be either a build tag or build number. By default,
                the run uses the build specified in the default run configuration for the Actor (typically latest).
            max_items: Deprecated, use `max_total_charge_usd` instead. Will be removed in version 5.0.0. Works only with
                legacy pay-per-result Actors.
            max_total_charge_usd: A limit on the total charged amount, in USD. Once the run exceeds it, the platform
                aborts the run, which takes a few seconds, so the final charge can slightly overshoot the limit.
            restart_on_error: If true, the Task run process will be restarted whenever it exits with
                a non-zero status code.
            memory_mbytes: Memory limit for the run, in megabytes. By default, the run uses a memory limit specified
                in the default run configuration for the Actor.
            timeout: Optional timeout for the run. By default, the run uses timeout specified in
                the default run configuration for the Actor. Using `inherit` will set timeout of the other Actor to the
                time remaining from this Actor timeout.
            webhooks: Optional webhooks (https://docs.apify.com/webhooks) associated with the Actor run, which can
                be used to receive a notification, e.g. when the Actor finished or failed. If you already have
                a webhook set up for the Actor, you do not have to add it again here.
            wait: The maximum time the server waits for the run to finish. If not provided, waits indefinitely.
            logger: Logger used to redirect logs from the Actor run. Using "default" literal means that a predefined
                default logger will be used. Setting `None` will disable any log propagation. Passing custom logger
                will redirect logs to the provided logger. With a logger, the method returns about 6 seconds after
                the run finishes or `wait` runs out, since the redirect waits that long for the last status message
                of the run. The timestamp of the last redirected log message is recorded with the run in the child run
                registry, and a later call that returns the recorded run, e.g. after a migration, continues the redirect
                1 ms after it. A recorded run whose log was not redirected yet gets its whole log redirected. That
                also holds for a recorded run that is already finished, unless its log was redirected up to its end.
            run_name: Optional name of the child run, unique within this Actor run. Every child run is recorded in the
                child run registry, and a later call with the same name returns the run recorded under it, also after a
                migration, reboot or resurrection of this Actor. The recorded run is returned in whatever status it is
                in, and a new run is started only when nothing is recorded under the name, or the recorded run no longer
                exists. Using `run_name` for a different Actor, task, input, `build`, `force_permission_level` or
                `webhooks` raises a `ValueError`. An input that is not sent as JSON is not checked, and a warning is
                logged. With `Configuration.auto_memoize_child_runs`, a call without `run_name` gets an implicit run
                name derived from these same values, so an identical call returns the recorded run, and an input that is
                not sent as JSON raises a `TypeError`. `run_name` must have 1 to 63 ASCII letters, digits, hyphens or
                underscores, or it raises a `ValueError`. It also raises a `ValueError` with child run tracking off.
                Named child runs are experimental, so their behavior and interface may change in future versions.
            abort_with_parent: If true, the child run is gracefully aborted when this Actor run receives the `ABORTING`
                event, or exits with any exit code (`Actor.exit()`, `Actor.fail()`, or leaving `async with Actor`, also
                with an exception), also after a migration, reboot or resurrection. A forced abort, a timeout, an
                out-of-memory kill, a process that ends without `Actor.exit()` or the exit after `Actor.reboot()` or
                `Actor.metamorph()` leaves the child running, and so does a child resurrected outside these methods,
                e.g. with `client.resurrect()`, since its recorded status stays terminal. For a call with a `run_name`
                that returns a recorded run, `True` and `False` replace the recorded value and `None` keeps it. Once the
                child runs are being aborted, a call with it raises a `RuntimeError` instead of starting a new run or
                returning a recorded active run that is not marked yet. It needs child run tracking and cannot be
                combined with a custom `token`.
            wait_for_resources: Whether to retry the start while the account lacks the memory or a concurrent-run slot
                for the run. The start is retried every 10 seconds. `True` retries until the run starts, and a
                `timedelta` stops that long after the first rejection and raises the last error. A run that asks for
                more memory than the account has in total never starts, so `True` retries it forever. It has no effect
                on a call that returns a recorded run. Nothing is recorded while the start is retried. With child run
                tracking on, once this Actor run is being aborted or is exiting, a start that waits for resources raises
                a `RuntimeError`.

        Returns:
            Info about the started Actor run.
        """
        self._check_child_run_options(run_name=run_name, abort_with_parent=abort_with_parent, token=token)

        if run_name is not None or self.configuration.auto_memoize_child_runs:
            _warn_child_runs_experimental()

        if max_items is not None:
            _warn_max_items_deprecated()

        client = self.new_client(token=token) if token else self.apify_client
        client_webhooks = to_client_representations(webhooks)

        task_client = client.task(task_id)
        started_run, key, _ = await self._start_child_run(
            run_name=run_name,
            client=client,
            timeout=timeout,
            start_run=partial(
                task_client.start,
                task_input=task_input,
                build=build,
                max_items=max_items,
                max_total_charge_usd=max_total_charge_usd,
                restart_on_error=restart_on_error,
                memory_mbytes=memory_mbytes,
                webhooks=client_webhooks,
                # A request that times out is retried, and a retried start request can start a second run.
                timeout='no_timeout',
            ),
            task_id=task_id,
            run_input=task_input,
            options=checksum_run_options(build=build, webhooks=client_webhooks),
            abort_with_parent=abort_with_parent,
            wait_for_resources=wait_for_resources,
        )
        run = await self._wait_for_child_run(key, client.run(started_run.id), started_run, wait=wait, logger=logger)

        if run is None:
            raise RuntimeError(f'Failed to call Task with ID "{task_id}".')

        return run

    @_ensure_context
    async def metamorph(
        self,
        target_actor_id: str,
        run_input: RunInput | None = None,
        *,
        target_actor_build: str | None = None,
        content_type: str | None = None,
        custom_after_sleep: timedelta | None = None,
    ) -> None:
        """Transform this Actor run to an Actor run of a different Actor.

        The platform stops the current Actor container and starts a new container with the new Actor instead. All
        the default storages are preserved, and the new input is stored under the `INPUT-METAMORPH-1` key in the same
        default key-value store. The target Actor also gets the child runs this Actor run recorded. Before the
        metamorph, this method waits up to 10 seconds for the child run starts that are already sent, and it holds
        back the ones that are not sent yet. If the metamorph request fails, they go out again. Otherwise, they wait
        until the container stops, or raise a `RuntimeError` if this Actor exits first.

        Args:
            target_actor_id: ID of the target Actor that the run should be transformed into
            run_input: The input to pass to the new run. A `dict`, or a list or tuple of `dict`s, is serialized to JSON.
                Bytes, a string, and a stream such as an open file are sent as they are, typically with a
                `content_type`.
            target_actor_build: The build of the target Actor. It can be either a build tag or build number.
                By default, the run uses the build specified in the default run configuration for the target Actor
                (typically the latest build).
            content_type: The content type of the input.
            custom_after_sleep: How long to sleep for after the metamorph, to wait for the container to be stopped.
        """
        if not self.is_at_home():
            self.log.warning('Actor.metamorph() is only supported when running on the Apify platform.')
            return

        if custom_after_sleep is None:
            custom_after_sleep = self.configuration.metamorph_after_sleep

        # If is_at_home() is True, configuration.actor_run_id is always set
        if not self.configuration.actor_run_id:
            raise RuntimeError('actor_run_id cannot be None when running on the Apify platform.')

        # The target Actor inherits the child run registry, so every run started here needs its record first. No new
        # start request goes out from here on, since this process can stop before it records the run.
        self._child_run_registry.pause_starts()
        try:
            await self._child_run_registry.wait_for_starts_in_flight()

            self.log.debug('Metamorphing the Actor run into target Actor %r.', target_actor_id)
            await self.apify_client.run(self.configuration.actor_run_id).metamorph(
                target_actor_id=target_actor_id,
                run_input=run_input,
                target_actor_build=target_actor_build,
                content_type=content_type,
            )
        except BaseException:
            self._child_run_registry.resume_starts()
            raise

        self._is_metamorphing = True

        if custom_after_sleep:
            await asyncio.sleep(custom_after_sleep.total_seconds())

    @_ensure_context
    async def reboot(
        self,
        *,
        event_listeners_timeout: timedelta | None = EVENT_LISTENERS_TIMEOUT,
        custom_after_sleep: timedelta | None = None,
    ) -> None:
        """Internally reboot this Actor.

        The system stops the current container and starts a new one, with the same run ID and default storages. The
        recorded child runs keep running, and the new container gets them back from the child run registry. Before
        the reboot, this method waits up to 10 seconds for the child run starts that are already sent, and it holds
        back the ones that are not sent yet. If the reboot request fails, they go out again. Otherwise, they wait
        until the container stops, or raise a `RuntimeError` if this Actor exits first.

        Args:
            event_listeners_timeout: How long should the Actor wait for Actor event listeners to finish before exiting.
            custom_after_sleep: How long to sleep for after the reboot, to wait for the container to be stopped.
        """
        if not self.is_at_home():
            self.log.warning('Actor.reboot() is only supported when running on the Apify platform.')
            return

        if self._is_rebooting:
            self.log.debug('Actor is already rebooting, skipping the additional reboot call.')
            return

        if not self.configuration.actor_run_id:
            raise RuntimeError('actor_run_id cannot be None when running on the Apify platform.')

        if custom_after_sleep is None:
            custom_after_sleep = self.configuration.metamorph_after_sleep

        self._is_rebooting = True
        starts_paused = False

        try:
            # Call all the listeners for the PERSIST_STATE and MIGRATING events, and wait for them to finish.
            # PERSIST_STATE listeners are called to allow the Actor to persist its state before the reboot.
            # MIGRATING listeners are called to allow the Actor to gracefully stop in-progress tasks before
            # the reboot. Typically, crawlers are listening for the MIGRATING event to stop processing new requests.
            # We can't just emit the events and wait for all listeners to finish,
            # because this method might be called from an event listener itself, and we would deadlock.
            # Read the mapping with `get` - subscripting it would insert entries for events nobody listens to.
            listeners_to_wrappers = self.event_manager._listeners_to_wrappers  # noqa: SLF001
            persist_state_listeners = flatten(listeners_to_wrappers.get(Event.PERSIST_STATE, {}).values())
            migrating_listeners = flatten(listeners_to_wrappers.get(Event.MIGRATING, {}).values())

            async def safe_dispatch(listener: Any, data: Any) -> None:
                try:
                    await listener(data)
                except Exception:
                    self.log.exception('A pre-reboot event listener failed')

            timeout = event_listeners_timeout.total_seconds() if event_listeners_timeout else None
            try:
                async with asyncio.timeout(timeout), asyncio.TaskGroup() as tg:
                    for listener in persist_state_listeners:
                        tg.create_task(safe_dispatch(listener, EventPersistStateData(is_migrating=True)))
                    for listener in migrating_listeners:
                        tg.create_task(safe_dispatch(listener, EventMigratingData()))
            except TimeoutError:
                self.log.warning('Pre-reboot event listeners did not finish within timeout; proceeding with reboot')

            # The next process gets the child runs back from the registry, so every started run needs its record. No
            # new start request goes out from here on, since this process can stop before it records the run.
            self._child_run_registry.pause_starts()
            starts_paused = True
            await self._child_run_registry.wait_for_starts_in_flight()

            self.log.debug('Rebooting the Actor run.')
            await self.apify_client.run(self.configuration.actor_run_id).reboot()
        except BaseException:
            # Reset the flag so that a failed or cancelled reboot can be retried.
            self._is_rebooting = False
            if starts_paused:
                self._child_run_registry.resume_starts()
            raise

        if custom_after_sleep:
            await asyncio.sleep(custom_after_sleep.total_seconds())

    @_ensure_context
    async def add_webhook(self, webhook: Webhook, *, idempotency_key: str | None = None) -> None:
        """Create an ad-hoc webhook for the current Actor run.

        This webhook lets you receive a notification when the Actor run finished or failed.

        Note that webhooks are only supported for Actors running on the Apify platform. When running the Actor locally,
        the function will print a warning and have no effect.

        For more information about Apify Actor webhooks, please see the [documentation](https://docs.apify.com/webhooks).

        Args:
            webhook: The webhook to be added. It is automatically bound to the current Actor run.
            idempotency_key: Deprecated. Pass `idempotency_key` on the `Webhook` instance instead.
                Will be removed in version 5.0.0.
        """
        if idempotency_key is not None:
            warnings.warn(
                'Passing `idempotency_key` to `Actor.add_webhook()` is deprecated and will be removed in version '
                '5.0.0. Set it on the `Webhook` instance instead.',
                DeprecationWarning,
                # The `ensure_context` wrapper sits between this method and the caller.
                stacklevel=3,
            )

        if not self.is_at_home():
            self.log.warning('Actor.add_webhook() is only supported when running on the Apify platform.')
            return

        # If is_at_home() is True, config.actor_run_id is always set
        if not self.configuration.actor_run_id:
            raise RuntimeError('actor_run_id cannot be None when running on the Apify platform.')

        # `Webhook`'s field names match `webhooks().create()`'s parameters, so we forward them by name rather
        # than listing each one.
        webhook_fields = asdict(webhook)

        if idempotency_key is not None:
            webhook_fields['idempotency_key'] = idempotency_key

        await self.apify_client.webhooks().create(
            **webhook_fields,
            actor_run_id=self.configuration.actor_run_id,
            is_ad_hoc=True,
        )

    @_ensure_context
    async def set_status_message(
        self,
        status_message: str,
        *,
        is_terminal: bool | None = None,
    ) -> Run | None:
        """Set the status message for the current Actor run.

        The status message is cosmetic, so a failed or timed-out update is logged as a warning and never raises.

        Args:
            status_message: The status message to set to the run.
            is_terminal: Set this flag to True if this is the final status message of the Actor run.

        Returns:
            The updated Actor run object, or `None` when no run was updated: when running locally, or when the update
            failed or timed out.
        """
        if not self.is_at_home():
            title = 'Terminal status message' if is_terminal else 'Status message'
            self.log.info('[%s]: %s', title, status_message)
            return None

        # If is_at_home() is True, config.actor_run_id is always set
        run_id = self.configuration.actor_run_id
        if not run_id:
            raise RuntimeError('actor_run_id cannot be None when running on the Apify platform.')

        run_client = self.apify_client.run(run_id)
        update = run_client.update(status_message=status_message, is_status_message_terminal=is_terminal)

        try:
            return await asyncio.wait_for(update, STATUS_MESSAGE_UPDATE_TIMEOUT.total_seconds())
        except TimeoutError:
            self.log.warning(
                'Failed to set status message for Actor run with ID "%s": the update timed out after %gs.',
                run_id,
                STATUS_MESSAGE_UPDATE_TIMEOUT.total_seconds(),
            )
        except Exception as exc:
            self.log.warning('Failed to set status message for Actor run with ID "%s": %s', run_id, exc)

        return None

    @_ensure_context
    async def create_proxy_configuration(
        self,
        *,
        actor_proxy_input: dict
        | None = None,  # this is the raw proxy input from the Actor run input, it is not spread or snake_cased in here
        password: str | None = None,
        groups: list[str] | None = None,
        country_code: str | None = None,
        subdivision_code: str | None = None,
        proxy_urls: list[str | None] | None = None,
        new_url_function: _NewUrlFunction | None = None,
    ) -> ProxyConfiguration | None:
        """Create a ProxyConfiguration object with the passed proxy configuration.

        Configures connection to a proxy server with the provided options. Proxy servers are used to prevent target
        websites from blocking your crawlers based on IP address rate limits or blacklists.

        For more details and code examples, see the `ProxyConfiguration` class.

        Args:
            actor_proxy_input: Proxy configuration field from the Actor input, if input has such input field. If you
                pass this argument, all the other arguments will be inferred from it.
            password: Password for the Apify Proxy. If not provided, will use os.environ['APIFY_PROXY_PASSWORD'],
                if available.
            groups: Proxy groups which the Apify Proxy should use, if provided.
            country_code: Country which the Apify Proxy should use, if provided.
            subdivision_code: Subdivision (e.g. US state) which the Apify Proxy should use, if provided.
                Requires `country_code` to be set. 1-3 character ISO 3166-2 code of uppercase letters/digits
                (e.g. `CA` for California).
            proxy_urls: Custom proxy server URLs which should be rotated through.
            new_url_function: Function which returns a custom proxy URL to be used.

        Returns:
            ProxyConfiguration object with the passed configuration, or None, if no proxy should be used based
            on the configuration, or if Apify Proxy was requested in a local run that cannot use it, for example
            because no password is available or the proxy access is denied.
        """
        if actor_proxy_input is not None:
            if actor_proxy_input.get('useApifyProxy', False):
                country_code = country_code or actor_proxy_input.get('apifyProxyCountry')
                subdivision_code = subdivision_code or actor_proxy_input.get('apifyProxySubdivision')
                groups = groups or actor_proxy_input.get('apifyProxyGroups')
            else:
                proxy_urls = actor_proxy_input.get('proxyUrls', [])
                if not proxy_urls:
                    return None

        proxy_configuration = ProxyConfiguration(
            password=password,
            groups=groups,
            country_code=country_code,
            subdivision_code=subdivision_code,
            proxy_urls=proxy_urls,
            new_url_function=new_url_function,
            _actor_config=self.configuration,
            _apify_client=self._apify_client,
        )

        is_proxy_usable = await proxy_configuration.initialize()
        if not is_proxy_usable:
            return None

        return proxy_configuration

    @_ensure_context
    async def use_state(
        self,
        default_value: dict[str, JsonSerializable] | None = None,
        *,
        key: str | None = None,
        kvs_name: str | None = None,
    ) -> MutableMapping[str, JsonSerializable]:
        """Easily create and manage state values. All state values are automatically persisted.

        Values can be modified by simply using the assignment operator.

        Args:
            default_value: The default value to initialize the state if it is not already set.
            key: The key in the key-value store where the state is stored. If not provided, a default key is used.
            kvs_name: The name of the key-value store where the state is stored. If not provided, the default
                key-value store associated with the Actor run is used.

        Returns:
            The state dictionary with automatic persistence.
        """
        self._use_state_stores.add(kvs_name)
        kvs = await self.open_key_value_store(name=kvs_name)
        return await kvs.get_auto_saved_value(key or self._ACTOR_STATE_KEY, default_value)

    async def _forward_crawler_status(self, event_data: EventCrawlerStatusData) -> None:
        """Set a crawler status message as the run status message on the Apify platform.

        Messages that arrive once the Actor is exiting are dropped, and the terminal message waits for an update that
        is already in flight, so no forwarded message can overwrite the terminal one. Each update is bounded by
        `STATUS_MESSAGE_UPDATE_TIMEOUT`, so a slow or unavailable API can't hold up the crawler or the Actor exit.
        """
        try:
            async with self._status_message_lock:
                if self._is_exiting:
                    return
                await self.set_status_message(event_data.message)
        except Exception:
            self.log.warning('Failed to forward the crawler status message to the Actor run', exc_info=True)

    async def _save_actor_state(self) -> None:
        async def safe_persist(kvs_name: str | None) -> None:
            try:
                store = await self.open_key_value_store(name=kvs_name)
                await store.persist_autosaved_values()
            except Exception:
                self.log.exception('Failed to persist auto-saved values', extra={'kvs_name': kvs_name})

        async with asyncio.TaskGroup() as tg:
            for kvs_name in self._use_state_stores:
                tg.create_task(safe_persist(kvs_name))

    def _get_default_exit_process(self) -> bool:
        """Return False for IPython and Scrapy environments, True otherwise."""
        if is_running_in_ipython():
            self.log.debug('Running in IPython, setting default `exit_process` to False.')
            return False

        # Consult `apify.scrapy._detection` only when it is already imported. A non-Scrapy Actor never
        # imports `apify.scrapy` (which pulls in Scrapy itself), so this avoids that cost and the old bug of
        # disabling `exit_process` just because Scrapy is an importable transitive dependency.
        scrapy_detection = sys.modules.get('apify.scrapy._detection')
        if scrapy_detection is not None and scrapy_detection.is_running_in_scrapy():
            self.log.debug('Running in Scrapy, setting default `exit_process` to False.')
            return False

        return True

    @staticmethod
    async def _find_input_file(input_key: str, directory: Path, label: str) -> Path | None:
        """Find the `<input_key>` or `<input_key>.json` input file in the given directory, if there is one."""
        candidates = [directory / input_key, directory / f'{input_key}.json']
        found = [path for path in candidates if await asyncio.to_thread(path.is_file)]

        if len(found) > 1:
            names = ', '.join(f'"{path.name}"' for path in found)
            raise RuntimeError(f'Found multiple input files in the {label}: {names}. Keep only one of them.')

        return found[0] if found else None

    @staticmethod
    async def _read_input_file(input_path: Path, input_key: str) -> Any:
        """Read the Actor input from the given `<input_key>` or `<input_key>.json` input file."""
        content = await asyncio.to_thread(input_path.read_bytes)

        try:
            return json.loads(content)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            if input_path.name == f'{input_key}.json':
                raise ValueError(f'The input file "{input_path}" is not valid JSON.') from exc
            return content

    def _resolve_run_timeout(self, timeout: timedelta | Literal['inherit'] | None) -> timedelta | None:
        """Resolve the `timeout` argument of the methods running other Actors into the run timeout for the API."""
        self._check_run_timeout(timeout)
        if timeout == 'inherit':
            return self._get_remaining_time()
        return timeout

    @staticmethod
    def _check_run_timeout(timeout: object) -> None:
        """Raise a `ValueError` if `timeout` is not a valid `timeout` argument of the methods running other Actors."""
        if timeout is None or timeout == 'inherit' or isinstance(timeout, timedelta):
            return
        raise ValueError(f'Invalid timeout {timeout!r}: expected `None`, `"inherit"`, or a `timedelta`.')

    def _get_remaining_time(self) -> timedelta | None:
        """Get time remaining from the Actor timeout, rounded up to whole seconds with minimum value of 1 second.

        API treats 0 second timeout as no timeout, the minimum acceptable timeout is 1 second.

        Returns `None` if not on an Apify platform.
        """
        smallest_possible_api_timeout = 1
        if self.is_at_home() and self.configuration.timeout_at:
            remaining = self.configuration.timeout_at - datetime.now(tz=UTC)
            return timedelta(seconds=max(math.ceil(remaining.total_seconds()), smallest_possible_api_timeout))

        self.log.warning(
            'Using the `inherit` argument is only possible when the Actor is running on the Apify platform and '
            'the timeout for the Actor run is set.',
            extra={'is_at_home': self.is_at_home(), 'timeout_at': self.configuration.timeout_at},
        )
        return None


Actor = cast('_ActorType', Proxy(_ActorType))
"""The entry point of the SDK, through which all the Actor operations should be done."""
