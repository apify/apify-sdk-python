from __future__ import annotations

import base64
import inspect
import os
import sys
import textwrap
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

import impit
import pytest

from apify_client import ApifyClient, ApifyClientAsync
from crawlee import service_locator

import apify._actor
from .._utils import generate_unique_resource_name
from apify._consts import ApifyEnvVars
from apify.storage_clients._apify._alias_resolving import AliasResolver

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Coroutine, Iterator, Mapping
    from decimal import Decimal

    from apify_client._literals import ActorPermissionLevel
    from apify_client._models import Run
    from apify_client._resource_clients import ActorClientAsync

_TOKEN_ENV_VAR = 'APIFY_TEST_USER_API_TOKEN'
_API_URL_ENV_VAR = 'APIFY_INTEGRATION_TESTS_API_URL'
_SDK_ROOT_PATH = Path(__file__).parent.parent.parent.resolve()
_PYTHON_VERSION = f'{sys.version_info[0]}.{sys.version_info[1]}'
_MAX_BUILD_ATTEMPTS = 2
_SKIP_ON_ACTOR_RUNTIME_MARKER = 'skip_on_actor_runtime'

# The Actors in these suites install browsers or Scrapy into their images, so their platform builds take several
# times longer than the rest of the suite.
_HEAVY_IMAGE_SUITES = ('tests/e2e/test_crawlee/', 'tests/e2e/test_scrapy/')

# How long to wait for a run's charged event counts to reach the platform. The charge endpoint buffers each charge in
# Redis, and the platform flushes the buffer to the run's `chargedEventCounts` every 5 s. A stalled flush holds its
# lock for up to 45 s, so a charge can take about 50 s to show up on the run.
CHARGE_PROPAGATION_TIMEOUT = 120


def _is_actor_runtime(api_url: str | None) -> bool:
    """Tell whether the API at `api_url` is the local Actor runtime, which serves its own `/actor-runtime` routes."""
    if api_url is None:
        return False

    try:
        response = impit.Client(timeout=10).get(f'{api_url}/actor-runtime/skill')
    except impit.HTTPError:
        return False

    return response.status_code == 200


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Schedule the tests with the heaviest Actor images first, and skip the tests the target API can't run.

    pytest-xdist distributes the collection in order, so the longest tests have to come first for the workers to
    finish at roughly the same time.
    """
    items.sort(key=lambda item: not item.nodeid.startswith(_HEAVY_IMAGE_SUITES))

    if not _is_actor_runtime(os.getenv(_API_URL_ENV_VAR)):
        return

    for item in items:
        marker = item.get_closest_marker(_SKIP_ON_ACTOR_RUNTIME_MARKER)
        if marker is None:
            continue

        reason = marker.kwargs['reason']
        item.add_marker(pytest.mark.skip(reason=f'Not supported by the local Actor runtime: {reason}'))


@pytest.fixture(scope='session')
def apify_token() -> str:
    api_token = os.getenv(_TOKEN_ENV_VAR)

    if not api_token:
        raise RuntimeError(f'{_TOKEN_ENV_VAR} environment variable is missing, cannot run tests!')

    return api_token


@pytest.fixture(scope='session')
def apify_client_async(apify_token: str) -> ApifyClientAsync:
    """Create an instance of the ApifyClientAsync."""
    api_url = os.getenv(_API_URL_ENV_VAR)
    return (
        ApifyClientAsync(token=apify_token) if api_url is None else ApifyClientAsync(token=apify_token, api_url=api_url)
    )


@pytest.fixture
def prepare_test_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Callable[[], None]:
    """Prepare the testing environment by resetting the global state before each test.

    This fixture ensures that the global state of the package is reset to a known baseline before each test runs.
    It also configures a temporary storage directory for test isolation.

    Args:
        monkeypatch: Test utility provided by pytest for patching.
        tmp_path: A unique temporary directory path provided by pytest for test isolation.

    Returns:
        A callable that prepares the test environment.
    """

    def _prepare_test_env() -> None:
        if hasattr(apify._actor.Actor, '__wrapped__'):
            delattr(apify._actor.Actor, '__wrapped__')

        apify._actor.Actor._active = False

        # Set the environment variable for the local storage directory to the temporary path.
        monkeypatch.setenv(ApifyEnvVars.LOCAL_STORAGE_DIR, str(tmp_path))

        # Reset the services in the service locator.
        service_locator._configuration = None
        service_locator._event_manager = None
        service_locator._storage_client = None
        service_locator.storage_instance_manager.clear_cache()

        # Reset the AliasResolver class state.
        AliasResolver._alias_map = {}
        AliasResolver._alias_init_lock = None

        # Verify that the test environment was set up correctly.
        assert os.environ.get(ApifyEnvVars.LOCAL_STORAGE_DIR) == str(tmp_path)

    return _prepare_test_env


@pytest.fixture(autouse=True)
def _isolate_test_environment(prepare_test_env: Callable[[], None]) -> None:
    """Isolate the testing environment by resetting global state before each test.

    This fixture ensures that each test starts with a clean slate and that any modifications during the test
    do not affect subsequent tests. It runs automatically for all tests.

    Args:
        prepare_test_env: Fixture to prepare the environment before each test.
    """
    prepare_test_env()


def _read_source_file(path: Path) -> str | bytes:
    """Read a file to upload as an Actor source file, as text when it is valid UTF-8."""
    try:
        return path.read_text(encoding='utf-8')
    except ValueError:
        return path.read_bytes()


@pytest.fixture(scope='session')
def actor_base_source_files() -> dict[str, str | bytes]:
    """Create a dictionary of the base source files for a testing Actor.

    It takes the files from `tests/e2e/actor_source_base` and adds the Apify SDK source code under `sdk/`. The Actor
    build installs the SDK from it, with every dependency pinned to the project lock file.
    """
    source_files: dict[str, str | bytes] = {}

    actor_source_base_path = _SDK_ROOT_PATH / 'tests/e2e/actor_source_base'
    for path in actor_source_base_path.glob('**/*'):
        if path.is_file():
            source_files[str(path.relative_to(actor_source_base_path))] = _read_source_file(path)

    sdk_paths = [_SDK_ROOT_PATH / file_name for file_name in ('pyproject.toml', 'uv.lock', 'README.md', 'LICENSE')]
    src_paths = (_SDK_ROOT_PATH / 'src').glob('**/*')
    sdk_paths.extend(path for path in src_paths if path.is_file() and '__pycache__' not in path.parts)

    for path in sdk_paths:
        source_files[f'sdk/{path.relative_to(_SDK_ROOT_PATH)}'] = _read_source_file(path)

    return source_files


class MakeActorFunction(Protocol):
    """A type for the `make_actor` fixture."""

    def __call__(
        self,
        label: str,
        *,
        main_func: Callable | None = None,
        main_py: str | None = None,
        source_files: Mapping[str, str | bytes] | None = None,
        additional_requirements: list[str] | None = None,
        memory_mbytes: int = 256,
    ) -> Awaitable[ActorClientAsync]:
        """Create a temporary Actor from the given main function or source files.

        The Actor will be uploaded to the Apify Platform, built there, and after the test finishes, it will
        be automatically deleted.

        You have to pass exactly one of the `main_func`, `main_py` and `source_files` arguments.

        Args:
            label: The label which will be a part of the generated Actor name.
            main_func: The main function of the Actor.
            main_py: The `actor/main.py` file of the Actor.
            source_files: A dictionary of the source files of the Actor.
            additional_requirements: A list of additional requirements to be added to the `requirements.txt`.
            memory_mbytes: The default memory allocation for the Actor run in MB.

        Returns:
            A resource client for the created Actor.
        """


@pytest.fixture(scope='session')
def make_actor(
    actor_base_source_files: dict[str, str | bytes],
    apify_token: str,
) -> Iterator[MakeActorFunction]:
    """Fixture for creating temporary Actors for testing purposes.

    This returns a function that creates a temporary Actor from the given main function or source files. The Actor
    will be uploaded to the Apify Platform, built there, and after the test finishes, it will be automatically deleted.
    """
    actors_for_cleanup: list[str] = []

    async def _make_actor(
        label: str,
        *,
        main_func: Callable | None = None,
        main_py: str | None = None,
        source_files: Mapping[str, str | bytes] | None = None,
        additional_requirements: list[str] | None = None,
        memory_mbytes: int = 256,
    ) -> ActorClientAsync:
        if not (main_func or main_py or source_files):
            raise TypeError('One of `main_func`, `main_py` or `source_files` arguments must be specified')

        if (main_func and main_py) or (main_func and source_files) or (main_py and source_files):
            raise TypeError('Cannot specify more than one of `main_func`, `main_py` and `source_files` arguments')

        api_url = os.getenv(_API_URL_ENV_VAR)
        client = (
            ApifyClientAsync(token=apify_token)
            if api_url is None
            else ApifyClientAsync(token=apify_token, api_url=api_url)
        )

        actor_name = generate_unique_resource_name(label)

        # Get the source of main_func and convert it into a reasonable main_py file.
        if main_func:
            func_source = textwrap.dedent(inspect.getsource(main_func))
            func_source = func_source.replace(f'def {main_func.__name__}(', 'def main(')  # ty: ignore[missing-attribute]
            main_py = '\n'.join(  # noqa: FLY002
                [
                    'import asyncio',
                    '',
                    'from apify import Actor',
                    '',
                    '',
                    '',
                    func_source,
                ]
            )

        if main_py:
            source_files = {'actor/main.py': main_py}

        assert source_files is not None

        # Copy the source files dict from the fixture so that we're not overwriting it, and merge the passed
        # argument in it.
        actor_source_files = actor_base_source_files.copy()
        actor_source_files.update(source_files)

        if additional_requirements:
            # Get the current requirements.txt content (as a string).
            req_content = actor_source_files.get('requirements.txt', '')
            if isinstance(req_content, bytes):
                req_content = req_content.decode('utf-8')
            # Append the additional requirements, each on a new line.
            additional_reqs = '\n'.join(additional_requirements)
            req_content = req_content.strip() + '\n' + additional_reqs + '\n'
            actor_source_files['requirements.txt'] = req_content

        # Reformat the source files in a format that the Apify API understands.
        source_files_for_api = []
        for file_name, file_contents in actor_source_files.items():
            if isinstance(file_contents, str):
                file_format = 'TEXT'
                if file_name.endswith('.py'):
                    file_contents = textwrap.dedent(file_contents).lstrip()  # noqa: PLW2901
            else:
                file_format = 'BASE64'
                file_contents = base64.b64encode(file_contents).decode('utf-8')  # noqa: PLW2901

            source_files_for_api.append(
                {
                    'name': file_name,
                    'format': file_format,
                    'content': file_contents,
                }
            )

        print(f'Creating Actor {actor_name}...')
        created_actor = await client.actors().create(
            name=actor_name,
            default_run_build='latest',
            default_run_memory_mbytes=memory_mbytes,
            default_run_timeout=timedelta(seconds=600),
            versions=[
                {
                    'versionNumber': '0.0',
                    'buildTag': 'latest',
                    'sourceType': 'SOURCE_FILES',
                    'sourceFiles': source_files_for_api,
                    # The Dockerfile reads the Python version of the test run as a build argument.
                    'envVars': [{'name': 'PYTHON_VERSION', 'value': _PYTHON_VERSION}],
                    'applyEnvVarsToBuild': True,
                }
            ],
        )

        actor_client = client.actor(created_actor.id)

        # Building the Actor on the platform involves network-dependent steps (pulling the base images and installing
        # Python dependencies in the Docker image), so a build can occasionally fail transiently. Retry a failed
        # build once before giving up.
        build_client_result = None
        for attempt in range(1, _MAX_BUILD_ATTEMPTS + 1):
            print(f'Building Actor {actor_name} (attempt {attempt}/{_MAX_BUILD_ATTEMPTS})...')
            build_result = await actor_client.build(version_number='0.0')
            build_client = client.build(build_result.id)
            build_client_result = await build_client.wait_for_finish(wait_duration=timedelta(seconds=600))

            if build_client_result is not None and build_client_result.status == 'SUCCEEDED':
                break

            build_status = build_client_result.status if build_client_result else None
            print(f'Build {build_result.id} of Actor {actor_name} finished with status {build_status}')

        assert build_client_result is not None
        assert build_client_result.status == 'SUCCEEDED'

        # We only mark the client for cleanup if the build succeeded, so that if something goes wrong here,
        # you have a chance to check the error.
        actors_for_cleanup.append(created_actor.id)

        return actor_client

    yield _make_actor

    # Delete all the generated Actors.
    for actor_id in actors_for_cleanup:
        api_url = os.getenv(_API_URL_ENV_VAR)

        apify_client = (
            ApifyClient(token=apify_token) if api_url is None else ApifyClient(token=apify_token, api_url=api_url)
        )

        actor_client = apify_client.actor(actor_id)
        actor = actor_client.get()

        if actor is not None and actor.pricing_infos:
            # Convert Pydantic models to dicts before mixing with plain dict
            existing_pricing_infos = [pi.model_dump(by_alias=True, exclude_none=True) for pi in actor.pricing_infos]
            # The API requires the new record to start strictly after all existing records.
            latest_started_at = max(pi.started_at for pi in actor.pricing_infos)
            new_started_at = max(latest_started_at, datetime.now(tz=UTC)) + timedelta(seconds=1)
            new_pricing_infos = [
                *existing_pricing_infos,
                {
                    'pricingModel': 'FREE',
                    'apifyMarginPercentage': 0.0,
                    'createdAt': new_started_at.isoformat(),
                    'startedAt': new_started_at.isoformat(),
                },
            ]
            actor_client.update(pricing_infos=new_pricing_infos)

        actor_client.delete()


class RunActorFunction(Protocol):
    """A type for the `run_actor` fixture."""

    def __call__(
        self,
        actor: ActorClientAsync,
        *,
        run_input: Any = None,
        max_total_charge_usd: Decimal | None = None,
        force_permission_level: ActorPermissionLevel | None = None,
    ) -> Coroutine[None, None, Run]:
        """Initiate an Actor run and wait for its completion.

        Args:
            actor: Actor async client, in testing context usually created by `make_actor` fixture.
            run_input: Optional input for the Actor run.
            force_permission_level: Override the Actor's permissions for this run.

        Returns:
            Actor run result.
        """


@pytest.fixture(scope='session')
def run_actor(apify_client_async: ApifyClientAsync) -> RunActorFunction:
    """Fixture for calling an Actor run and waiting for its completion.

    This fixture returns a function that initiates an Actor run with optional run input, waits for its completion,
    and retrieves the final result. It uses the `wait_for_finish` method with a timeout of 10 minutes.
    """

    async def _run_actor(
        actor: ActorClientAsync,
        *,
        run_input: Any = None,
        max_total_charge_usd: Decimal | None = None,
        force_permission_level: ActorPermissionLevel | None = None,
    ) -> Run:
        call_result = await actor.call(
            run_input=run_input,
            max_total_charge_usd=max_total_charge_usd,
            force_permission_level=force_permission_level,
        )

        assert call_result is not None, 'Failed to start Actor run: missing run ID in the response.'

        run_client = apify_client_async.run(call_result.id)
        client_actor_run = await run_client.wait_for_finish(wait_duration=timedelta(seconds=600))

        assert client_actor_run is not None, 'Actor run did not finish successfully within the expected time.'

        return client_actor_run

    return _run_actor
