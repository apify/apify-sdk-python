import json
from decimal import Decimal
from pathlib import Path

import pytest

from apify_client._models import PayPerEventActorPricingInfo
from crawlee import Request, service_locator
from crawlee._types import BasicCrawlingContext
from crawlee.configuration import Configuration as CrawleeConfiguration
from crawlee.crawlers import BasicCrawler
from crawlee.errors import ServiceConflictError

from apify import Actor
from apify import Configuration as ApifyConfiguration
from apify.storage_clients._smart_apify._storage_client import SmartApifyStorageClient


@pytest.mark.parametrize(
    ('is_at_home', 'disable_browser_sandbox_in', 'disable_browser_sandbox_out'),
    [
        pytest.param(False, False, False, id='local-not-disabled'),
        pytest.param(False, True, True, id='local-disabled'),
        pytest.param(True, False, True, id='at-home-not-disabled'),
        pytest.param(True, True, True, id='at-home-disabled'),
    ],
)
def test_disable_browser_sandbox(
    *, is_at_home: bool, disable_browser_sandbox_in: bool, disable_browser_sandbox_out: bool
) -> None:
    assert (
        ApifyConfiguration(
            is_at_home=is_at_home, disable_browser_sandbox=disable_browser_sandbox_in
        ).disable_browser_sandbox
        == disable_browser_sandbox_out
    )


async def test_existing_apify_config_respected_by_actor() -> None:
    """Set Apify Configuration in service_locator and verify that Actor respects it."""
    max_used_cpu_ratio = 0.123456  # Some unique value to verify configuration
    apify_config = ApifyConfiguration(max_used_cpu_ratio=max_used_cpu_ratio)
    service_locator.set_configuration(apify_config)
    async with Actor:
        pass

    returned_config = service_locator.get_configuration()
    assert returned_config is apify_config


async def test_existing_crawlee_config_respected_by_actor() -> None:
    """Set Crawlee Configuration in service_locator and verify that Actor respects it."""
    max_used_cpu_ratio = 0.123456  # Some unique value to verify configuration
    crawlee_config = CrawleeConfiguration(max_used_cpu_ratio=max_used_cpu_ratio)
    service_locator.set_configuration(crawlee_config)
    async with Actor:
        pass

    assert Actor.configuration is not crawlee_config
    assert isinstance(Actor.configuration, ApifyConfiguration)
    # Make sure the Crawlee Configuration was used to create ApifyConfiguration in Actor
    assert Actor.configuration.max_used_cpu_ratio == max_used_cpu_ratio


async def test_existing_apify_config_throws_error_when_set_in_actor() -> None:
    """Test that passing explicit configuration to actor after service locator configuration was already set,
    raises exception."""
    service_locator.set_configuration(ApifyConfiguration())
    with pytest.raises(ServiceConflictError):
        async with Actor(configuration=ApifyConfiguration()):
            pass


async def test_setting_config_after_actor_raises_exception() -> None:
    """Test that setting configuration in service locator after actor was created raises an exception."""
    async with Actor():
        with pytest.raises(ServiceConflictError):
            service_locator.set_configuration(ApifyConfiguration())


async def test_actor_using_input_configuration() -> None:
    """Test that configuration passed to Actor is stored in the service locator."""
    apify_config = ApifyConfiguration()
    async with Actor(configuration=apify_config):
        pass

    assert service_locator.get_configuration() is apify_config


async def test_crawler_implicit_configuration_through_actor() -> None:
    """Test that crawler uses Actor configuration unless explicit configuration was passed to it."""
    apify_config = ApifyConfiguration()
    async with Actor(configuration=apify_config):
        crawler = BasicCrawler()

    assert crawler._service_locator.get_configuration() is apify_config
    assert service_locator.get_configuration() is apify_config


async def test_crawler_implicit_configuration() -> None:
    """Test that crawler and Actor use implicit service_locator based configuration unless explicit configuration
    was passed to them."""
    async with Actor():
        assert Actor.configuration is service_locator.get_configuration()
        crawler = BasicCrawler()

    assert Actor.configuration is service_locator.get_configuration()
    assert Actor.configuration is crawler._service_locator.get_configuration()


async def test_crawler_implicit_local_storage() -> None:
    """Test that crawler and Actor use implicit ApifyFileSystemStorageClient."""
    async with Actor():
        crawler = BasicCrawler()

    assert isinstance(service_locator.get_storage_client(), SmartApifyStorageClient)
    assert isinstance(crawler._service_locator.get_storage_client(), SmartApifyStorageClient)


async def test_crawlers_own_configuration(tmp_path: Path) -> None:
    """Test that crawlers can use own configurations without crashing."""
    config_actor = ApifyConfiguration()
    dir_1 = tmp_path / 'dir_1'
    dir_2 = tmp_path / 'dir_2'
    config_crawler_1 = ApifyConfiguration()
    config_actor.storage_dir = str(dir_1)
    config_crawler_2 = ApifyConfiguration()
    config_crawler_2.storage_dir = str(dir_2)

    async with Actor(configuration=config_actor):

        async def request_handler(context: BasicCrawlingContext) -> None:
            Actor.log.info(f'Processing: {context.request.url}')

        crawler_1 = BasicCrawler(configuration=config_crawler_1, request_handler=request_handler)
        crawler_2 = BasicCrawler(configuration=config_crawler_2, request_handler=request_handler)
        await crawler_1.add_requests([Request.from_url(url='http://example.com/1')])
        await crawler_2.add_requests(
            [Request.from_url(url='http://example.com/2'), Request.from_url(url='http://example.com/3')]
        )

        await crawler_1.run()
        await crawler_2.run()

    assert service_locator.get_configuration() is config_actor
    assert crawler_1._service_locator.get_configuration() is config_crawler_1
    assert crawler_2._service_locator.get_configuration() is config_crawler_2

    assert crawler_1.statistics.state.requests_total == 1
    assert crawler_2.statistics.state.requests_total == 2


async def test_crawler_global_configuration() -> None:
    """Test that crawler and Actor use service_locator based configuration unless explicit configuration
    was passed to them."""
    config_global = ApifyConfiguration()
    service_locator.set_configuration(config_global)

    async with Actor():
        crawler = BasicCrawler()

    assert service_locator.get_configuration() is config_global
    assert crawler._service_locator.get_configuration() is config_global


async def test_crawler_uses_implicit_apify_config() -> None:
    """Test that Actor is using implicit ApifyConfiguration in Actor context."""
    async with Actor:
        assert isinstance(Actor.configuration, ApifyConfiguration)


async def test_storages_retrieved_is_different_with_different_config(tmp_path: Path) -> None:
    """Test that retrieving storage depends on used configuration."""
    dir_1 = tmp_path / 'dir_1'
    dir_2 = tmp_path / 'dir_2'
    config_actor = ApifyConfiguration()
    config_actor.storage_dir = str(dir_1)
    config_crawler = ApifyConfiguration()
    config_crawler.storage_dir = str(dir_2)

    async with Actor(configuration=config_actor):
        actor_kvs = await Actor.open_key_value_store()
        actor_dataset = await Actor.open_dataset()
        actor_rq = await Actor.open_request_queue()

        crawler = BasicCrawler(configuration=config_crawler)
        crawler_kvs = await crawler.get_key_value_store()
        crawler_dataset = await crawler.get_dataset()
        crawler_rq = await crawler.get_request_manager()

    assert actor_kvs is not crawler_kvs
    assert actor_dataset is not crawler_dataset
    assert actor_rq is not crawler_rq


async def test_storages_retrieved_is_same_with_equivalent_config() -> None:
    """Test that retrieving storage depends on used configuration. If two equivalent configuration(even if they are
    different instances) are used it returns same storage."""
    config_actor = ApifyConfiguration()
    config_crawler = ApifyConfiguration()

    async with Actor(configuration=config_actor):
        actor_kvs = await Actor.open_key_value_store()
        actor_dataset = await Actor.open_dataset()
        actor_rq = await Actor.open_request_queue()

        crawler = BasicCrawler(configuration=config_crawler)
        crawler_kvs = await crawler.get_key_value_store()
        crawler_dataset = await crawler.get_dataset()
        crawler_rq = await crawler.get_request_manager()

    assert actor_kvs is crawler_kvs
    assert actor_dataset is crawler_dataset
    assert actor_rq is crawler_rq


async def test_storages_retrieved_is_same_with_same_config() -> None:
    """Test that retrieving storage is same if same configuration is used."""
    async with Actor():
        actor_kvs = await Actor.open_key_value_store()
        actor_dataset = await Actor.open_dataset()
        actor_rq = await Actor.open_request_queue()

        crawler = BasicCrawler()
        crawler_kvs = await crawler.get_key_value_store()
        crawler_dataset = await crawler.get_dataset()
        crawler_rq = await crawler.get_request_manager()

    assert actor_kvs is crawler_kvs
    assert actor_dataset is crawler_dataset
    assert actor_rq is crawler_rq


def test_apify_configuration_is_always_used(caplog: pytest.LogCaptureFixture) -> None:
    """Set Crawlee Configuration in Actor and verify that Apify Configuration is used with warning."""
    max_used_cpu_ratio = 0.123456  # Some unique value to verify configuration

    service_locator.set_configuration(CrawleeConfiguration(max_used_cpu_ratio=max_used_cpu_ratio))

    assert Actor.configuration.max_used_cpu_ratio == max_used_cpu_ratio
    assert isinstance(Actor.configuration, ApifyConfiguration)
    assert (
        'Non Apify Configuration is set in the `service_locator` in the SDK context. '
        'It is recommended to set `apify.Configuration` explicitly as early as possible by using '
        'service_locator.set_configuration'
    ) in caplog.messages


def test_env_vars_populate_correctly(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test that configuration values are populated from environment variables."""
    monkeypatch.setenv('APIFY_TOKEN', 'my-test-token')
    monkeypatch.setenv('APIFY_ACTOR_ID', 'actor-123')
    monkeypatch.setenv('APIFY_ACT_RUN_ID', 'run-456')
    monkeypatch.setenv('APIFY_IS_AT_HOME', '1')
    monkeypatch.setenv('APIFY_API_BASE_URL', 'https://custom-api.apify.com')
    config = ApifyConfiguration()
    assert config.token == 'my-test-token'
    assert config.actor_id == 'actor-123'
    assert config.actor_run_id == 'run-456'
    assert config.is_at_home is True
    assert config.api_base_url == 'https://custom-api.apify.com'


def test_default_values() -> None:
    """Test that default values are set correctly."""
    config = ApifyConfiguration()
    assert config.is_at_home is False
    assert config.api_base_url == 'https://api.apify.com'
    assert config.api_public_base_url == 'https://api.apify.com'
    assert config.proxy_hostname == 'proxy.apify.com'
    assert config.proxy_port == 8000
    assert config.input_key == 'INPUT'
    assert config.token is None
    assert config.actor_id is None
    assert config.actor_run_id is None
    assert config.max_total_charge_usd is None
    assert config.test_pay_per_event is False


def test_max_paid_dataset_items_zero_is_preserved(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test that max_paid_dataset_items=0 is not treated as falsy and converted to None."""
    monkeypatch.setenv('ACTOR_MAX_PAID_DATASET_ITEMS', '0')
    config = ApifyConfiguration()
    assert config.max_paid_dataset_items == 0


def test_max_total_charge_usd_zero_is_preserved(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test that max_total_charge_usd=0 is not treated as falsy and converted to None."""
    monkeypatch.setenv('ACTOR_MAX_TOTAL_CHARGE_USD', '0')
    config = ApifyConfiguration()
    assert config.max_total_charge_usd == Decimal(0)


def test_max_paid_dataset_items_empty_string_becomes_none(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test that an empty env var for max_paid_dataset_items is converted to None."""
    monkeypatch.setenv('ACTOR_MAX_PAID_DATASET_ITEMS', '')
    config = ApifyConfiguration()
    assert config.max_paid_dataset_items is None


def test_max_total_charge_usd_empty_string_becomes_none(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test that an empty env var for max_total_charge_usd is converted to None."""
    monkeypatch.setenv('ACTOR_MAX_TOTAL_CHARGE_USD', '')
    config = ApifyConfiguration()
    assert config.max_total_charge_usd is None


def test_max_total_charge_usd_decimal_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test that max_total_charge_usd is parsed as Decimal from env var."""
    from decimal import Decimal

    monkeypatch.setenv('ACTOR_MAX_TOTAL_CHARGE_USD', '42.50')
    config = ApifyConfiguration()
    assert config.max_total_charge_usd == Decimal('42.50')
    assert isinstance(config.max_total_charge_usd, Decimal)


def test_actor_pricing_info_from_json_env_var(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test that actor_pricing_info is parsed from JSON env var."""

    pricing_json = json.dumps(
        {
            'pricingModel': 'PAY_PER_EVENT',
            'apifyMarginPercentage': 0.0,
            'createdAt': '2024-01-01T00:00:00.000Z',
            'startedAt': '2024-01-01T00:00:00.000Z',
            'pricingPerEvent': {
                'actorChargeEvents': {
                    'search': {
                        'eventPriceUsd': '0.01',
                        'eventTitle': 'Search event',
                        'eventDescription': 'Search event description',
                    }
                }
            },
        }
    )
    monkeypatch.setenv('APIFY_ACTOR_PRICING_INFO', pricing_json)
    config = ApifyConfiguration()
    assert config.actor_pricing_info is not None
    assert config.actor_pricing_info.pricing_model == 'PAY_PER_EVENT'


def test_actor_pricing_info_env_var_without_event_description(monkeypatch: pytest.MonkeyPatch) -> None:
    """A charge event without `eventDescription`, as the platform sends it, parses with an empty description."""
    pricing_json = json.dumps(
        {
            'pricingModel': 'PAY_PER_EVENT',
            'apifyMarginPercentage': 0.0,
            'createdAt': '2024-01-01T00:00:00.000Z',
            'startedAt': '2024-01-01T00:00:00.000Z',
            'pricingPerEvent': {
                'actorChargeEvents': {
                    'search': {
                        'eventPriceUsd': 0.01,
                        'eventTitle': 'Search event',
                    }
                }
            },
        }
    )
    monkeypatch.setenv('APIFY_ACTOR_PRICING_INFO', pricing_json)
    config = ApifyConfiguration()
    assert isinstance(config.actor_pricing_info, PayPerEventActorPricingInfo)
    actor_charge_events = config.actor_pricing_info.pricing_per_event.actor_charge_events
    assert actor_charge_events is not None
    assert actor_charge_events['search'].event_title == 'Search event'
    assert actor_charge_events['search'].event_description == ''


def test_actor_pricing_info_dict_without_event_description_is_not_mutated() -> None:
    """Filling in a missing `eventDescription` leaves the caller's pricing-info dict untouched."""
    search_event = {'eventPriceUsd': 0.01, 'eventTitle': 'Search event'}
    pricing_info = {
        'pricingModel': 'PAY_PER_EVENT',
        'apifyMarginPercentage': 0.0,
        'createdAt': '2024-01-01T00:00:00.000Z',
        'startedAt': '2024-01-01T00:00:00.000Z',
        'pricingPerEvent': {'actorChargeEvents': {'search': search_event}},
    }
    config = ApifyConfiguration(actor_pricing_info=pricing_info)
    assert isinstance(config.actor_pricing_info, PayPerEventActorPricingInfo)
    assert 'eventDescription' not in search_event


@pytest.mark.parametrize('env_value', [pytest.param('', id='empty-string'), pytest.param('{}', id='empty-object')])
def test_actor_pricing_info_env_var_empty_becomes_none(monkeypatch: pytest.MonkeyPatch, env_value: str) -> None:
    """Platform sends `APIFY_ACTOR_PRICING_INFO={}` for Actors without a pricing model.

    Without a `pricingModel` discriminator, the pydantic union cannot resolve — treat it as no pricing info.
    """
    monkeypatch.setenv('APIFY_ACTOR_PRICING_INFO', env_value)
    config = ApifyConfiguration()
    assert config.actor_pricing_info is None


def test_actor_storage_json_env_var(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test that actor_storages_json is parsed from JSON env var."""
    datasets = {'default': 'default_dataset_id', 'custom': 'custom_dataset_id'}
    request_queues = {'default': 'default_request_queue_id', 'custom': 'custom_request_queue_id'}
    key_value_stores = {'default': 'default_key_value_store_id', 'custom': 'custom_key_value_store_id'}

    actor_storages_json = json.dumps(
        {
            'datasets': datasets,
            'requestQueues': request_queues,
            'keyValueStores': key_value_stores,
        }
    )
    monkeypatch.setenv('ACTOR_STORAGES_JSON', actor_storages_json)
    config = ApifyConfiguration()
    assert config.actor_storages
    assert config.actor_storages['datasets'] == datasets
    assert config.actor_storages['request_queues'] == request_queues
    assert config.actor_storages['key_value_stores'] == key_value_stores


@pytest.mark.parametrize(
    ('env_var', 'attr', 'expected'),
    [
        pytest.param('APIFY_TIMEOUT_AT', 'timeout_at', None, id='timeout-at'),
        pytest.param('ACTOR_MAX_PAID_DATASET_ITEMS', 'max_paid_dataset_items', None, id='max-paid-dataset-items'),
        pytest.param('ACTOR_MAX_TOTAL_CHARGE_USD', 'max_total_charge_usd', None, id='max-total-charge-usd'),
        pytest.param('APIFY_USER_IS_PAYING', 'user_is_paying', False, id='user-is-paying'),
        pytest.param('APIFY_IS_AT_HOME', 'is_at_home', False, id='is-at-home'),
        pytest.param('APIFY_PROXY_PORT', 'proxy_port', 8000, id='proxy-port'),
        pytest.param('ACTOR_BUILD_TAGS', 'actor_build_tags', None, id='build-tags'),
        pytest.param('ACTOR_TASK_ID', 'actor_task_id', None, id='task-id'),
    ],
)
def test_empty_string_env_var_falls_back_to_default(
    monkeypatch: pytest.MonkeyPatch, env_var: str, attr: str, expected: object
) -> None:
    """An env var set to '' is read as unset, so the field gets its default."""
    monkeypatch.setenv(env_var, '')
    config = ApifyConfiguration()
    assert getattr(config, attr) == expected


def test_empty_env_var_falls_through_to_next_alias(monkeypatch: pytest.MonkeyPatch) -> None:
    """An empty env var does not hide a later alias that is set."""
    monkeypatch.setenv('ACTOR_DEFAULT_DATASET_ID', '')
    monkeypatch.setenv('APIFY_DEFAULT_DATASET_ID', 'dataset-id')
    config = ApifyConfiguration()
    assert config.default_dataset_id == 'dataset-id'
