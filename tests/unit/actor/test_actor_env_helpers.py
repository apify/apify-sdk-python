from __future__ import annotations

import random
import string
import warnings
from datetime import datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import pytest
from pydantic_core import TzInfo

from apify import Actor
from apify._consts import ActorEnvVars, ApifyEnvVars

INTEGER_ENV_VARS: list[ActorEnvVars | ApifyEnvVars] = [
    ActorEnvVars.MAX_PAID_DATASET_ITEMS,
    ActorEnvVars.MEMORY_MBYTES,
    ActorEnvVars.STANDBY_PORT,
    ActorEnvVars.WEB_SERVER_PORT,
    ApifyEnvVars.DEDICATED_CPUS,
    ApifyEnvVars.LOG_LEVEL,
    ApifyEnvVars.METAMORPH_AFTER_SLEEP_MILLIS,
    ApifyEnvVars.PERSIST_STATE_INTERVAL_MILLIS,
    ApifyEnvVars.PROXY_PORT,
    ApifyEnvVars.SYSTEM_INFO_INTERVAL_MILLIS,
]

FLOAT_ENV_VARS: list[ActorEnvVars | ApifyEnvVars] = [
    ActorEnvVars.MAX_TOTAL_CHARGE_USD,
    ApifyEnvVars.MAX_USED_CPU_RATIO,
]

BOOL_ENV_VARS: list[ApifyEnvVars] = [
    ApifyEnvVars.AUTO_MEMOIZE_CHILD_RUNS,
    ApifyEnvVars.DISABLE_BROWSER_SANDBOX,
    ApifyEnvVars.HEADLESS,
    ApifyEnvVars.IS_AT_HOME,
    ApifyEnvVars.PERSIST_STORAGE,
    ApifyEnvVars.PURGE_ON_START,
    ApifyEnvVars.USER_IS_PAYING,
]

DATETIME_ENV_VARS: list[ActorEnvVars] = [
    ActorEnvVars.STARTED_AT,
    ActorEnvVars.TIMEOUT_AT,
]

STRING_ENV_VARS: list[ActorEnvVars | ApifyEnvVars] = [
    ActorEnvVars.BUILD_ID,
    ActorEnvVars.BUILD_NUMBER,
    ActorEnvVars.DEFAULT_DATASET_ID,
    ActorEnvVars.DEFAULT_KEY_VALUE_STORE_ID,
    ActorEnvVars.DEFAULT_REQUEST_QUEUE_ID,
    ActorEnvVars.EVENTS_WEBSOCKET_URL,
    ActorEnvVars.FULL_NAME,
    ActorEnvVars.ID,
    ActorEnvVars.INPUT_KEY,
    ActorEnvVars.PERMISSION_LEVEL,
    ActorEnvVars.RUN_ID,
    ActorEnvVars.STANDBY_URL,
    ActorEnvVars.TASK_ID,
    ActorEnvVars.WEB_SERVER_URL,
    ApifyEnvVars.API_BASE_URL,
    ApifyEnvVars.API_PUBLIC_BASE_URL,
    ApifyEnvVars.DEFAULT_BROWSER_PATH,
    ApifyEnvVars.INPUT_SECRETS_PRIVATE_KEY_FILE,
    ApifyEnvVars.INPUT_SECRETS_PRIVATE_KEY_PASSPHRASE,
    ApifyEnvVars.LOCAL_STORAGE_DIR,
    ApifyEnvVars.LOG_FORMAT,
    ApifyEnvVars.META_ORIGIN,
    ApifyEnvVars.PROXY_HOSTNAME,
    ApifyEnvVars.PROXY_PASSWORD,
    ApifyEnvVars.PROXY_STATUS_URL,
    ApifyEnvVars.SDK_LATEST_VERSION,
    ApifyEnvVars.TOKEN,
    ApifyEnvVars.USER_ID,
    ApifyEnvVars.WORKFLOW_KEY,
]

COMMA_SEPARATED_LIST_ENV_VARS: list[ActorEnvVars] = [
    ActorEnvVars.BUILD_TAGS,
]

if TYPE_CHECKING:
    from pathlib import Path


async def test_actor_is_not_at_home_when_local() -> None:
    async with Actor as actor:
        is_at_home = actor.is_at_home()
        assert is_at_home is False


async def test_get_env_with_randomized_env_vars(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    ignored_env_vars = {
        ApifyEnvVars.SDK_LATEST_VERSION,
        ApifyEnvVars.LOG_FORMAT,
        ApifyEnvVars.LOG_LEVEL,
        ApifyEnvVars.LOCAL_STORAGE_DIR,
        ActorEnvVars.STANDBY_PORT,
        ApifyEnvVars.PERSIST_STORAGE,
    }

    # Set up random env vars
    expected_get_env = dict[str, Any]()
    expected_get_env[ApifyEnvVars.LOG_LEVEL.name.lower()] = 'INFO'

    for int_env_var in INTEGER_ENV_VARS:
        if int_env_var in ignored_env_vars:
            continue

        int_get_env_var = int_env_var.name.lower()
        expected_get_env[int_get_env_var] = random.randint(1, 99999)
        monkeypatch.setenv(int_env_var, f'{expected_get_env[int_get_env_var]}')

    for float_env_var in FLOAT_ENV_VARS:
        if float_env_var in ignored_env_vars:
            continue

        float_get_env_var = float_env_var.name.lower()
        if float_env_var == ActorEnvVars.MAX_TOTAL_CHARGE_USD:
            expected_get_env[float_get_env_var] = Decimal(random.random())
        else:
            expected_get_env[float_get_env_var] = random.random()
        monkeypatch.setenv(float_env_var, f'{expected_get_env[float_get_env_var]}')

    for bool_env_var in BOOL_ENV_VARS:
        if bool_env_var in ignored_env_vars:
            continue

        bool_get_env_var = bool_env_var.name.lower()
        expected_get_env[bool_get_env_var] = random.choice([True, False])
        monkeypatch.setenv(bool_env_var, f'{"true" if expected_get_env[bool_get_env_var] else "false"}')

    expected_get_env[ApifyEnvVars.IS_AT_HOME.name.lower()] = False
    monkeypatch.setenv(ApifyEnvVars.IS_AT_HOME, 'false')

    for datetime_env_var in DATETIME_ENV_VARS:
        if datetime_env_var in ignored_env_vars:
            continue

        datetime_get_env_var = datetime_env_var.name.lower()
        expected_get_env[datetime_get_env_var] = datetime.now(TzInfo(0))
        monkeypatch.setenv(
            datetime_env_var,
            expected_get_env[datetime_get_env_var].strftime('%Y-%m-%dT%H:%M:%S.%fZ'),
        )

    for string_env_var in STRING_ENV_VARS:
        if string_env_var in ignored_env_vars:
            continue

        string_get_env_var = string_env_var.name.lower()
        expected_value = ''.join(random.choices(string.ascii_uppercase + string.digits, k=10))
        # URLs have to be valid
        if string_get_env_var.endswith('url'):
            expected_value = f'http://example.com/{expected_value}'
        expected_get_env[string_get_env_var] = expected_value
        monkeypatch.setenv(string_env_var, expected_get_env[string_get_env_var])

    for list_env_var in COMMA_SEPARATED_LIST_ENV_VARS:
        if list_env_var in ignored_env_vars:
            continue

        available_values = ['val1', 'val2']

        list_get_env_var = list_env_var.name.lower()
        expected_value_count = random.randint(0, len(available_values))
        values = random.sample(available_values, expected_value_count)
        monkeypatch.setenv(list_env_var, ','.join(values))
        # An empty env var counts as unset, so an empty list gives `None`, the same as a missing env var.
        expected_get_env[list_get_env_var] = values or None

        # Test behavior with missing env var in case of empty list
        if expected_value_count == 0 and random.random() < 0.5:
            monkeypatch.delenv(list_env_var)

    # We need this override so that the actor doesn't fail when connecting to the platform events websocket
    monkeypatch.delenv(ActorEnvVars.EVENTS_WEBSOCKET_URL)
    expected_get_env[ActorEnvVars.EVENTS_WEBSOCKET_URL.name.lower()] = None

    # Adjust expectations for timedelta fields
    for env_name, env_value in expected_get_env.items():
        if env_name.endswith('_millis'):
            expected_get_env[env_name] = timedelta(milliseconds=env_value)

    # Convert dedicated_cpus to float
    expected_get_env[ApifyEnvVars.DEDICATED_CPUS.name.lower()] = float(
        expected_get_env[ApifyEnvVars.DEDICATED_CPUS.name.lower()]
    )

    # LOCAL_STORAGE_DIR is excluded from randomization to avoid creating directories in the project root.
    # Its value is set by the _isolate_test_environment fixture to tmp_path.
    expected_get_env[ApifyEnvVars.LOCAL_STORAGE_DIR.name.lower()] = str(tmp_path)

    # These env vars are not randomized above, so they fall back to their Configuration defaults.
    expected_get_env[ActorEnvVars.STORAGES_JSON.name.lower()] = None
    expected_get_env[ActorEnvVars.TEST_PAY_PER_EVENT.name.lower()] = False
    expected_get_env[ApifyEnvVars.ACTOR_PRICING_INFO.name.lower()] = None
    expected_get_env[ApifyEnvVars.CHARGED_ACTOR_EVENT_COUNTS.name.lower()] = None

    await Actor.init()
    with pytest.warns(FutureWarning, match=r'`Actor.get_env\(\)` is deprecated'):
        env = Actor.get_env()
    assert env == expected_get_env

    await Actor.exit()


async def test_get_env_warns_about_deprecation() -> None:
    """`Actor.get_env()` emits a `FutureWarning` that recommends `Actor.configuration` and points at the caller."""
    async with Actor:
        with pytest.warns(FutureWarning, match=r'`Actor.get_env\(\)` is deprecated.*`Actor.configuration`') as record:
            Actor.get_env()

    # The garbage collector can emit unrelated warnings, e.g. a `ResourceWarning`, inside the block.
    future_warnings = [warning for warning in record if warning.category is FutureWarning]
    assert len(future_warnings) == 1
    assert future_warnings[0].filename == __file__


async def test_get_env_warns_about_deprecation_once() -> None:
    """Calling `Actor.get_env()` again, also from a different line, emits no second deprecation warning."""
    async with Actor:
        with pytest.warns(FutureWarning, match=r'`Actor.get_env\(\)` is deprecated'):
            Actor.get_env()

        with warnings.catch_warnings():
            warnings.simplefilter('error', FutureWarning)
            Actor.get_env()
