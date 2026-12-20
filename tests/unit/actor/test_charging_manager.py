from __future__ import annotations

import asyncio
from datetime import datetime
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, MagicMock, call

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from apify_client._models import ActorChargeEvent, PayPerEventActorPricingInfo
from crawlee import service_locator
from crawlee.events._types import Event, EventPersistStateData

from apify._charging import CHARGING_STATE_KEY, LEGACY_CHARGING_STATE_KEY, ChargingManagerImplementation
from apify._configuration import Configuration
from apify.storages import KeyValueStore


def _make_config(**kwargs: Any) -> Configuration:
    """Helper to create a Configuration with sensible defaults for charging tests.

    Note: Some Configuration fields have BeforeValidators that convert falsy values to None
    (e.g. charged_event_counts={} -> None). We bypass this by setting such fields directly
    on the constructed object after initialization.
    """
    # Fields that need to be set directly to bypass BeforeValidator(lambda data: data or None)
    post_init_fields = {}
    for field_name in ('actor_pricing_info', 'charged_event_counts'):
        if field_name in kwargs:
            post_init_fields[field_name] = kwargs.pop(field_name)

    defaults: dict[str, Any] = {
        'is_at_home': False,
        'actor_run_id': None,
        'max_total_charge_usd': None,
        'purge_on_start': False,
        'test_pay_per_event': False,
    }
    defaults.update(kwargs)
    config = Configuration(**defaults)

    # Set fields that would be mangled by validators
    for field_name, value in post_init_fields.items():
        object.__setattr__(config, field_name, value)

    return config


def _make_ppe_pricing_info(events: dict[str, Decimal] | None = None) -> PayPerEventActorPricingInfo:
    """Helper to create PayPerEventActorPricingInfo."""
    if events is None:
        events = {'search': Decimal('0.01'), 'scrape': Decimal('0.05')}
    charge_events = {
        name: ActorChargeEvent.model_validate(
            {'eventPriceUsd': price, 'eventTitle': f'{name} event', 'eventDescription': f'{name} event description'}
        )
        for name, price in events.items()
    }
    return PayPerEventActorPricingInfo.model_validate(
        {
            'pricingModel': 'PAY_PER_EVENT',
            'apifyMarginPercentage': 0.0,
            'createdAt': '2024-01-01T00:00:00.000Z',
            'startedAt': '2024-01-01T00:00:00.000Z',
            'pricingPerEvent': {
                'actorChargeEvents': {name: event.model_dump(by_alias=True) for name, event in charge_events.items()}
            },
        }
    )


@pytest.fixture
def mock_client() -> MagicMock:
    client = MagicMock()
    client.run = MagicMock(return_value=MagicMock(get=AsyncMock(return_value=None), charge=AsyncMock()))
    return client


async def test_charge_without_ppe_model_prints_warning(
    mock_client: MagicMock, caplog: pytest.LogCaptureFixture
) -> None:
    """Test that charging without PPE model logs a warning and returns zero charged_count."""
    config = _make_config(
        actor_pricing_info=None,
        charged_event_counts={},
    )
    cm = ChargingManagerImplementation(config, mock_client)
    async with cm:
        result = await cm.charge('search', count=1)
        assert result.charged_count == 0
        assert result.event_charge_limit_reached is False
        assert 'does not use the pay-per-event pricing' in caplog.text


async def test_charge_without_ppe_warning_printed_once(
    mock_client: MagicMock, caplog: pytest.LogCaptureFixture
) -> None:
    """Test that the not-PPE warning is printed only once."""
    config = _make_config(actor_pricing_info=None, charged_event_counts={})
    cm = ChargingManagerImplementation(config, mock_client)
    async with cm:
        await cm.charge('search', count=1)
        await cm.charge('search', count=1)
    assert caplog.text.count('does not use the pay-per-event pricing') == 1


async def test_charge_known_event_locally(mock_client: MagicMock) -> None:
    """Test charging a known event in local PPE mode."""
    pricing_info = _make_ppe_pricing_info({'search': Decimal('0.01')})
    config = _make_config(
        test_pay_per_event=True,
        actor_pricing_info=pricing_info,
        charged_event_counts={},
        max_total_charge_usd=Decimal('10.00'),
    )
    cm = ChargingManagerImplementation(config, mock_client)
    async with cm:
        result = await cm.charge('search', count=5)
        assert result.charged_count == 5
        assert cm.get_charged_event_count('search') == 5


async def test_charge_partial_count_over_budget(mock_client: MagicMock) -> None:
    """Test that a count exceeding the budget reports only the events that fit."""
    pricing_info = _make_ppe_pricing_info({'search': Decimal('1.00')})
    config = _make_config(
        test_pay_per_event=True,
        actor_pricing_info=pricing_info,
        charged_event_counts={},
        max_total_charge_usd=Decimal('3.00'),
    )
    cm = ChargingManagerImplementation(config, mock_client)
    async with cm:
        result = await cm.charge('search', count=5)
        assert result.charged_count == 3
        assert result.event_charge_limit_reached is True


async def test_charge_unknown_event_locally(
    mock_client: MagicMock,
) -> None:
    """Test charging an unknown event locally uses price of 1."""
    pricing_info = _make_ppe_pricing_info({'search': Decimal('0.01')})
    config = _make_config(
        test_pay_per_event=True,
        actor_pricing_info=pricing_info,
        charged_event_counts={},
        max_total_charge_usd=Decimal('10.00'),
    )
    cm = ChargingManagerImplementation(config, mock_client)
    async with cm:
        result = await cm.charge('unknown_event', count=1)
        assert result.charged_count == 1


async def test_calculate_total_charged_amount(mock_client: MagicMock) -> None:
    """Test total charged amount calculation."""
    pricing_info = _make_ppe_pricing_info({'search': Decimal('0.01'), 'scrape': Decimal('0.05')})
    config = _make_config(
        test_pay_per_event=True,
        actor_pricing_info=pricing_info,
        charged_event_counts={},
        max_total_charge_usd=Decimal('100.00'),
    )
    cm = ChargingManagerImplementation(config, mock_client)
    async with cm:
        await cm.charge('search', count=10)
        await cm.charge('scrape', count=2)
        total = cm.calculate_total_charged_amount()
        assert total == Decimal('0.10') + Decimal('0.10')  # 10*0.01 + 2*0.05


async def test_get_pricing_info_structure(mock_client: MagicMock) -> None:
    """Test get_pricing_info returns correct structure."""
    pricing_info = _make_ppe_pricing_info({'search': Decimal('0.01')})
    config = _make_config(
        test_pay_per_event=True,
        actor_pricing_info=pricing_info,
        charged_event_counts={},
        max_total_charge_usd=Decimal('10.00'),
    )
    cm = ChargingManagerImplementation(config, mock_client)
    async with cm:
        info = cm.get_pricing_info()
        assert info.is_pay_per_event is True
        assert info.pricing_model == 'PAY_PER_EVENT'
        assert info.max_total_charge_usd == Decimal('10.00')
        assert 'search' in info.per_event_prices
        assert info.per_event_prices['search'] == Decimal('0.01')


async def test_tier_priced_event_is_skipped(mock_client: MagicMock) -> None:
    """A tier-priced PPE event (no eventPriceUsd) must parse and be skipped, not crash."""
    pricing_info = PayPerEventActorPricingInfo.model_validate(
        {
            'pricingModel': 'PAY_PER_EVENT',
            'apifyMarginPercentage': 0.0,
            'createdAt': '2024-01-01T00:00:00.000Z',
            'startedAt': '2024-01-01T00:00:00.000Z',
            'pricingPerEvent': {
                'actorChargeEvents': {
                    'flat': {
                        'eventPriceUsd': 0.02,
                        'eventTitle': 'Flat event',
                        'eventDescription': '',
                    },
                    'tiered': {
                        'eventTitle': 'Tiered event',
                        'eventDescription': '',
                        'eventTieredPricingUsd': {},
                    },
                }
            },
        }
    )
    config = _make_config(
        test_pay_per_event=True,
        actor_pricing_info=pricing_info,
        charged_event_counts={},
        max_total_charge_usd=Decimal('10.00'),
    )
    cm = ChargingManagerImplementation(config, mock_client)
    async with cm:
        info = cm.get_pricing_info()
        # The flat event is registered with its price; the tier-priced event is skipped.
        assert info.per_event_prices == {'flat': Decimal('0.02')}


async def test_get_charged_event_count_unknown_event(mock_client: MagicMock) -> None:
    """Test get_charged_event_count returns 0 for unknown events."""
    config = _make_config(actor_pricing_info=None, charged_event_counts={})
    cm = ChargingManagerImplementation(config, mock_client)
    async with cm:
        assert cm.get_charged_event_count('nonexistent') == 0


async def test_fetch_pricing_from_env_vars(mock_client: MagicMock) -> None:
    """Test that pricing info is fetched from env vars when available."""
    pricing_info = _make_ppe_pricing_info({'search': Decimal('0.01')})
    config = _make_config(
        actor_pricing_info=pricing_info,
        charged_event_counts={'search': 5},
        max_total_charge_usd=Decimal('10.00'),
    )
    cm = ChargingManagerImplementation(config, mock_client)
    async with cm:
        assert cm.get_charged_event_count('search') == 5


async def test_fetch_pricing_local_without_env_vars(mock_client: MagicMock) -> None:
    """Test local development without pricing env vars returns no pricing model."""
    config = _make_config()
    cm = ChargingManagerImplementation(config, mock_client)
    async with cm:
        info = cm.get_pricing_info()
        assert info.pricing_model is None
        assert info.is_pay_per_event is False


async def test_aexit_without_aenter_raises(mock_client: MagicMock) -> None:
    """Test that exiting without entering raises RuntimeError."""
    config = _make_config()
    cm = ChargingManagerImplementation(config, mock_client)
    with pytest.raises(RuntimeError, match='Exiting an uninitialized ChargingManager'):
        await cm.__aexit__(None, None, None)


async def test_test_pay_per_event_at_home_raises(mock_client: MagicMock) -> None:
    """Test that test_pay_per_event at home raises ValueError."""
    config = _make_config(
        is_at_home=True,
        test_pay_per_event=True,
        actor_run_id='test-run-id',
    )
    cm = ChargingManagerImplementation(config, mock_client)
    with pytest.raises(ValueError, match='only supported in a local development environment'):
        async with cm:
            pass


async def test_get_max_total_charge_usd(mock_client: MagicMock) -> None:
    """Test get_max_total_charge_usd returns the configured value."""
    config = _make_config(
        max_total_charge_usd=Decimal('42.50'),
        actor_pricing_info=None,
        charged_event_counts={},
    )
    cm = ChargingManagerImplementation(config, mock_client)
    async with cm:
        assert cm.get_max_total_charge_usd() == Decimal('42.50')


async def test_max_total_charge_usd_zero_reports_no_charges(mock_client: MagicMock) -> None:
    """Test max_total_charge_usd=0 is preserved (not converted to inf), so no charge fits within it."""
    pricing_info = _make_ppe_pricing_info({'search': Decimal('0.01')})
    config = _make_config(
        test_pay_per_event=True,
        actor_pricing_info=pricing_info,
        charged_event_counts={},
        max_total_charge_usd=Decimal(0),
    )
    cm = ChargingManagerImplementation(config, mock_client)
    async with cm:
        assert cm.get_max_total_charge_usd() == Decimal(0)
        assert cm.is_event_charge_limit_reached('search') is True
        result = await cm.charge('search', count=5)
        assert result.charged_count == 0
        assert result.event_charge_limit_reached is True

        result = await cm.charge('search', count=5)
        assert result.charged_count == 0


async def test_max_total_charge_usd_zero_preserved_without_pricing(mock_client: MagicMock) -> None:
    """Test max_total_charge_usd=0 is preserved through the no-pricing fallback path."""
    config = _make_config(
        max_total_charge_usd=Decimal(0),
        actor_pricing_info=None,
        charged_event_counts={},
    )
    cm = ChargingManagerImplementation(config, mock_client)
    async with cm:
        assert cm.get_max_total_charge_usd() == Decimal(0)


async def test_compute_push_data_limit_no_ppe(mock_client: MagicMock) -> None:
    """Returns items_count when no PPE pricing is configured (prices are zero)."""
    config = _make_config(actor_pricing_info=None, charged_event_counts={})
    cm = ChargingManagerImplementation(config, mock_client)
    async with cm:
        result = cm.compute_push_data_limit(10, 'some-event', is_default_dataset=True)
        assert result == 10


async def test_compute_push_data_limit_ignores_budget_without_ppe(mock_client: MagicMock) -> None:
    """Returns items_count for a run that is not pay-per-event, even with a zero budget set locally."""
    config = _make_config(actor_pricing_info=None, charged_event_counts={}, max_total_charge_usd=Decimal(0))
    cm = ChargingManagerImplementation(config, mock_client)
    async with cm:
        result = cm.compute_push_data_limit(10, 'some-event', is_default_dataset=True)
        assert result == 10


async def test_compute_push_data_limit_within_budget(mock_client: MagicMock) -> None:
    """Returns full items_count when combined budget is sufficient for all items."""
    pricing_info = _make_ppe_pricing_info({'click': Decimal('0.01'), 'apify-default-dataset-item': Decimal('0.01')})
    config = _make_config(
        test_pay_per_event=True,
        actor_pricing_info=pricing_info,
        charged_event_counts={},
        max_total_charge_usd=Decimal('10.00'),
    )
    cm = ChargingManagerImplementation(config, mock_client)
    async with cm:
        # combined price = 0.02/item, budget = 10.00, max = 500
        result = cm.compute_push_data_limit(5, 'click', is_default_dataset=True)
        assert result == 5


async def test_compute_push_data_limit_budget_exceeded(mock_client: MagicMock) -> None:
    """Returns capped count when combined price (explicit + synthetic) exceeds budget."""
    pricing_info = _make_ppe_pricing_info({'scrape': Decimal('1.00'), 'apify-default-dataset-item': Decimal('1.00')})
    config = _make_config(
        test_pay_per_event=True,
        actor_pricing_info=pricing_info,
        charged_event_counts={},
        max_total_charge_usd=Decimal('3.00'),
    )
    cm = ChargingManagerImplementation(config, mock_client)
    async with cm:
        # combined price = 2.00/item, budget = 3.00, max = floor(3/2) = 1
        result = cm.compute_push_data_limit(5, 'scrape', is_default_dataset=True)
        assert result == 1


async def test_compute_push_data_limit_without_default_dataset(mock_client: MagicMock) -> None:
    """When not pushing to the default dataset, only explicit event price is considered."""
    pricing_info = _make_ppe_pricing_info({'scrape': Decimal('1.00'), 'apify-default-dataset-item': Decimal('1.00')})
    config = _make_config(
        test_pay_per_event=True,
        actor_pricing_info=pricing_info,
        charged_event_counts={},
        max_total_charge_usd=Decimal('3.00'),
    )
    cm = ChargingManagerImplementation(config, mock_client)
    async with cm:
        # explicit price only = 1.00/item, budget = 3.00, max = floor(3/1) = 3
        result = cm.compute_push_data_limit(5, 'scrape', is_default_dataset=False)
        assert result == 3


@pytest.mark.parametrize(
    ('charged_count', 'expected_limit'),
    [
        pytest.param(3, 1, id='exhausted-budget'),
        pytest.param(4, 0, id='over-budget'),
    ],
)
async def test_compute_push_data_limit_exhausted_budget(
    mock_client: MagicMock, charged_count: int, expected_limit: int
) -> None:
    """Returns one item for the overcharge when the budget is exhausted, and none once the run is over budget."""
    pricing_info = _make_ppe_pricing_info({'scrape': Decimal('1.00')})
    config = _make_config(
        test_pay_per_event=True,
        actor_pricing_info=pricing_info,
        charged_event_counts={'scrape': charged_count},
        max_total_charge_usd=Decimal('3.00'),
    )
    cm = ChargingManagerImplementation(config, mock_client)
    async with cm:
        result = cm.compute_push_data_limit(5, 'scrape', is_default_dataset=False)
        assert result == expected_limit


async def test_charge_limit_reached(mock_client: MagicMock) -> None:
    """Test that event_charge_limit_reached is True when budget is exhausted."""
    pricing_info = _make_ppe_pricing_info({'search': Decimal('5.00')})
    config = _make_config(
        test_pay_per_event=True,
        actor_pricing_info=pricing_info,
        charged_event_counts={},
        max_total_charge_usd=Decimal('5.00'),
    )
    cm = ChargingManagerImplementation(config, mock_client)
    async with cm:
        result1 = await cm.charge('search', count=1)
        assert result1.charged_count == 1
        assert result1.event_charge_limit_reached is True

        result2 = await cm.charge('search', count=1)
        assert result2.charged_count == 0
        assert result2.event_charge_limit_reached is True

        result3 = await cm.charge('search', count=1)
        assert result3.charged_count == 0
        assert result3.event_charge_limit_reached is True


async def test_is_event_charge_limit_reached_within_budget(mock_client: MagicMock) -> None:
    """Test that is_event_charge_limit_reached returns False when budget allows at least one more charge."""
    pricing_info = _make_ppe_pricing_info({'search': Decimal('1.00')})
    config = _make_config(
        test_pay_per_event=True,
        actor_pricing_info=pricing_info,
        charged_event_counts={},
        max_total_charge_usd=Decimal('5.00'),
    )
    cm = ChargingManagerImplementation(config, mock_client)
    async with cm:
        assert cm.is_event_charge_limit_reached('search') is False
        await cm.charge('search', count=3)
        assert cm.is_event_charge_limit_reached('search') is False


async def test_is_event_charge_limit_reached_budget_exhausted(mock_client: MagicMock) -> None:
    """Test that is_event_charge_limit_reached returns True when budget can no longer cover a single event."""
    pricing_info = _make_ppe_pricing_info({'search': Decimal('5.00')})
    config = _make_config(
        test_pay_per_event=True,
        actor_pricing_info=pricing_info,
        charged_event_counts={},
        max_total_charge_usd=Decimal('5.00'),
    )
    cm = ChargingManagerImplementation(config, mock_client)
    async with cm:
        assert cm.is_event_charge_limit_reached('search') is False
        await cm.charge('search', count=1)
        assert cm.is_event_charge_limit_reached('search') is True


async def test_compute_chargeable_returns_all_known_events(mock_client: MagicMock) -> None:
    """Test that compute_chargeable returns entries for all known event types."""
    pricing_info = _make_ppe_pricing_info({'search': Decimal('1.00'), 'scrape': Decimal('2.00')})
    config = _make_config(
        test_pay_per_event=True,
        actor_pricing_info=pricing_info,
        charged_event_counts={},
        max_total_charge_usd=Decimal('10.00'),
    )
    cm = ChargingManagerImplementation(config, mock_client)
    async with cm:
        chargeable = cm.compute_chargeable()
        assert set(chargeable.keys()) == {'search', 'scrape'}
        assert chargeable['search'] == 10
        assert chargeable['scrape'] == 5


async def test_compute_chargeable_updates_after_charge(mock_client: MagicMock) -> None:
    """Test that compute_chargeable reflects remaining budget after charging."""
    pricing_info = _make_ppe_pricing_info({'search': Decimal('1.00'), 'scrape': Decimal('2.00')})
    config = _make_config(
        test_pay_per_event=True,
        actor_pricing_info=pricing_info,
        charged_event_counts={},
        max_total_charge_usd=Decimal('10.00'),
    )
    cm = ChargingManagerImplementation(config, mock_client)
    async with cm:
        chargeable = cm.compute_chargeable()
        assert chargeable['search'] == 10
        assert chargeable['scrape'] == 5

        await cm.charge('search', count=4)
        chargeable = cm.compute_chargeable()

        # $6.00 remaining: search=$1.00 → 6, scrape=$2.00 → 3
        assert chargeable['search'] == 6
        assert chargeable['scrape'] == 3


async def test_charge_forwards_idempotency_key_to_client(mock_client: MagicMock) -> None:
    """Test that the idempotency key is passed through to the API client."""
    pricing_info = _make_ppe_pricing_info({'search': Decimal('1.00')})
    config = _make_config(
        is_at_home=True,
        actor_run_id='test-run-id',
        actor_pricing_info=pricing_info,
        charged_event_counts={},
        max_total_charge_usd=Decimal('10.00'),
    )
    cm = ChargingManagerImplementation(config, mock_client)
    async with cm:
        await cm.charge('search', count=2, idempotency_key='key-1')
        mock_client.run.return_value.charge.assert_awaited_once_with(
            'search', count=2, idempotency_key='key-1', request_id=None
        )

        # Without a key the client gets None and generates a unique one per call, so nothing is deduplicated.
        mock_client.run.return_value.charge.reset_mock()
        await cm.charge('search', count=1)
        mock_client.run.return_value.charge.assert_awaited_once_with(
            'search', count=1, idempotency_key=None, request_id=None
        )


async def test_charge_deduplicates_repeated_idempotency_key(
    mock_client: MagicMock, caplog: pytest.LogCaptureFixture
) -> None:
    """Test that a repeated key skips both the API call and the local charging state update."""
    pricing_info = _make_ppe_pricing_info({'search': Decimal('1.00'), 'scrape': Decimal('2.00')})
    config = _make_config(
        is_at_home=True,
        actor_run_id='test-run-id',
        actor_pricing_info=pricing_info,
        charged_event_counts={},
        max_total_charge_usd=Decimal('10.00'),
    )
    cm = ChargingManagerImplementation(config, mock_client)
    async with cm:
        first = await cm.charge('search', count=2, idempotency_key='key-1')
        assert first.charged_count == 2

        # The repeat reports what was charged under this key originally, whatever count it asks for.
        repeated = await cm.charge('search', count=1, idempotency_key='key-1')
        assert repeated.charged_count == 2

        assert cm.get_charged_event_count('search') == 2
        assert mock_client.run.return_value.charge.await_count == 1

        # A distinct key is charged as usual.
        await cm.charge('search', count=1, idempotency_key='key-2')
        assert cm.get_charged_event_count('search') == 3
        assert mock_client.run.return_value.charge.await_count == 2

        # Like on the platform, the key alone decides - a repeat naming another event is skipped with a warning.
        assert (await cm.charge('scrape', count=1, idempotency_key='key-1')).charged_count == 0
        assert cm.get_charged_event_count('scrape') == 0
        assert mock_client.run.return_value.charge.await_count == 2
        assert "was already used to charge for event 'search'" in caplog.text


async def test_charge_deduplicates_events_the_api_never_receives(mock_client: MagicMock) -> None:
    """Test that events counted locally without an API call are deduplicated by the key as well."""
    pricing_info = PayPerEventActorPricingInfo.model_validate(
        {
            'pricingModel': 'PAY_PER_EVENT',
            'apifyMarginPercentage': 0.0,
            'createdAt': '2024-01-01T00:00:00.000Z',
            'startedAt': '2024-01-01T00:00:00.000Z',
            'pricingPerEvent': {
                'actorChargeEvents': {
                    'apify-default-dataset-item': {
                        'eventPriceUsd': 0.50,
                        'eventTitle': 'Dataset item',
                        'eventDescription': '',
                    },
                    'search': {
                        'eventPriceUsd': 1.00,
                        'eventTitle': 'Search event',
                        'eventDescription': '',
                    },
                    'tiered': {
                        'eventTieredPricingUsd': {},
                        'eventTitle': 'Tiered event',
                        'eventDescription': '',
                    },
                }
            },
        }
    )
    config = _make_config(
        is_at_home=True,
        actor_run_id='test-run-id',
        actor_pricing_info=pricing_info,
        charged_event_counts={},
        max_total_charge_usd=Decimal('10.00'),
    )
    cm = ChargingManagerImplementation(config, mock_client)
    async with cm:
        # A synthetic, a tier-priced and an unknown event all skip the API, yet each one is counted locally.
        for event_name, key in (('apify-default-dataset-item', 'key-1'), ('tiered', 'key-2'), ('typo-event', 'key-3')):
            await cm.charge(event_name, count=1, idempotency_key=key)
            await cm.charge(event_name, count=1, idempotency_key=key)
            assert cm.get_charged_event_count(event_name) == 1

        mock_client.run.return_value.charge.assert_not_awaited()
        assert cm.calculate_total_charged_amount() == Decimal('0.50')


async def test_charge_rejects_blank_idempotency_key(mock_client: MagicMock) -> None:
    """Test that a blank idempotency key is refused."""
    pricing_info = _make_ppe_pricing_info({'search': Decimal('1.00')})
    config = _make_config(
        is_at_home=True,
        actor_run_id='test-run-id',
        actor_pricing_info=pricing_info,
        charged_event_counts={},
        max_total_charge_usd=Decimal('10.00'),
    )
    cm = ChargingManagerImplementation(config, mock_client)
    async with cm:
        for key in ('', '   '):
            with pytest.raises(ValueError, match='must not be blank'):
                await cm.charge('search', count=1, idempotency_key=key)

        mock_client.run.return_value.charge.assert_not_awaited()


async def test_charge_forgets_idempotency_key_after_ttl(mock_client: MagicMock) -> None:
    """Test that a repeat after the key expired is charged again."""
    pricing_info = _make_ppe_pricing_info({'search': Decimal('1.00')})
    config = _make_config(
        is_at_home=True,
        actor_run_id='test-run-id',
        actor_pricing_info=pricing_info,
        charged_event_counts={},
        max_total_charge_usd=Decimal('10.00'),
    )
    cm = ChargingManagerImplementation(config, mock_client)
    async with cm:
        await cm.charge('search', count=1, idempotency_key='key-1')
        cache = cm._idempotent_charges
        now = cache.timer()

        # Just inside the three-minute window the key is still remembered.
        cache.expire(now + 170)
        await cm.charge('search', count=1, idempotency_key='key-1')
        assert mock_client.run.return_value.charge.await_count == 1

        # Once the window has passed the key is forgotten and the charge goes out again.
        cache.expire(now + 180)
        await cm.charge('search', count=1, idempotency_key='key-1')
        assert cm.get_charged_event_count('search') == 2
        assert mock_client.run.return_value.charge.await_count == 2


async def test_concurrent_charges_under_one_key_charge_once(mock_client: MagicMock) -> None:
    """Test that concurrent charges under one key result in a single charge."""
    pricing_info = _make_ppe_pricing_info({'search': Decimal('1.00')})
    config = _make_config(
        is_at_home=True,
        actor_run_id='test-run-id',
        actor_pricing_info=pricing_info,
        charged_event_counts={},
        max_total_charge_usd=Decimal('10.00'),
    )
    cm = ChargingManagerImplementation(config, mock_client)
    async with cm:
        results = await asyncio.gather(
            *(cm.charge('search', count=1, idempotency_key='key-1') for _ in range(5)),
        )

        assert [result.charged_count for result in results] == [1] * 5
        assert cm.get_charged_event_count('search') == 1
        assert mock_client.run.return_value.charge.await_count == 1


async def test_charge_counts_a_retried_failed_charge_once(mock_client: MagicMock) -> None:
    """Test that a charge whose API call failed is not counted, so a retry under the same key counts once."""
    pricing_info = _make_ppe_pricing_info({'search': Decimal('1.00')})
    config = _make_config(
        is_at_home=True,
        actor_run_id='test-run-id',
        actor_pricing_info=pricing_info,
        charged_event_counts={},
        max_total_charge_usd=Decimal('10.00'),
    )
    cm = ChargingManagerImplementation(config, mock_client)
    async with cm:
        mock_client.run.return_value.charge.side_effect = RuntimeError('request failed')
        with pytest.raises(RuntimeError):
            await cm.charge('search', count=1, idempotency_key='key-1')

        assert cm.get_charged_event_count('search') == 0
        assert cm.calculate_total_charged_amount() == Decimal('0.00')

        # The platform may have received the failed request anyway, so the retry goes out under the same key.
        mock_client.run.return_value.charge.side_effect = None
        assert (await cm.charge('search', count=1, idempotency_key='key-1')).charged_count == 1
        assert cm.get_charged_event_count('search') == 1
        assert cm.calculate_total_charged_amount() == Decimal('1.00')


async def test_charge_deduplicates_idempotency_key_off_platform(mock_client: MagicMock) -> None:
    """Test that the key registry deduplicates repeats in local PPE mode, where no API call is made at all."""
    pricing_info = _make_ppe_pricing_info({'search': Decimal('1.00')})
    config = _make_config(
        test_pay_per_event=True,
        actor_pricing_info=pricing_info,
        charged_event_counts={},
        max_total_charge_usd=Decimal('10.00'),
    )
    cm = ChargingManagerImplementation(config, mock_client)
    async with cm:
        assert (await cm.charge('search', count=2, idempotency_key='key-1')).charged_count == 2
        assert (await cm.charge('search', count=2, idempotency_key='key-1')).charged_count == 2

        assert cm.get_charged_event_count('search') == 2
        mock_client.run.return_value.charge.assert_not_awaited()


async def test_charge_over_budget_registers_full_count(mock_client: MagicMock) -> None:
    """Test that a charge over the remaining budget reports what fits, while the full count is sent and counted."""
    pricing_info = _make_ppe_pricing_info({'search': Decimal('1.00')})
    config = _make_config(
        is_at_home=True,
        actor_run_id='test-run-id',
        actor_pricing_info=pricing_info,
        charged_event_counts={},
        max_total_charge_usd=Decimal('2.00'),
    )
    cm = ChargingManagerImplementation(config, mock_client)
    async with cm:
        assert (await cm.charge('search', count=5, idempotency_key='key-1')).charged_count == 2
        mock_client.run.return_value.charge.assert_awaited_once_with(
            'search', count=5, idempotency_key='key-1', request_id=None
        )

        assert (await cm.charge('search', count=5, idempotency_key='key-1')).charged_count == 2
        assert cm.get_charged_event_count('search') == 5
        assert mock_client.run.return_value.charge.await_count == 1


@pytest.mark.parametrize(
    'is_at_home',
    [
        pytest.param(True, id='on-platform'),
        pytest.param(False, id='local'),
    ],
)
async def test_charge_over_budget_reports_only_what_fits(
    mock_client: MagicMock,
    *,
    is_at_home: bool,
) -> None:
    """A charge over the budget reports only the events that fit, while every charge is counted and sent in full."""
    pricing_info = _make_ppe_pricing_info({'search': Decimal('1.00')})
    config = _make_config(
        is_at_home=is_at_home,
        actor_run_id='test-run-id' if is_at_home else None,
        test_pay_per_event=not is_at_home,
        actor_pricing_info=pricing_info,
        charged_event_counts={'search': 2},
        max_total_charge_usd=Decimal('3.00'),
    )
    cm = ChargingManagerImplementation(config, mock_client)
    async with cm:
        result = await cm.charge('search', count=5)
        assert result.charged_count == 1
        assert result.event_charge_limit_reached is True
        assert cm.get_charged_event_count('search') == 7

        result = await cm.charge('search', count=1)
        assert result.charged_count == 0
        assert result.event_charge_limit_reached is True
        assert cm.get_charged_event_count('search') == 8

    if is_at_home:
        assert mock_client.run.return_value.charge.await_args_list == [
            call('search', count=5, idempotency_key=None, request_id=None),
            call('search', count=1, idempotency_key=None, request_id=None),
        ]
    else:
        mock_client.run.return_value.charge.assert_not_called()


async def test_charge_over_budget_reaches_the_platform(mock_client: MagicMock) -> None:
    """A run whose counts already exceed the budget sends its charges to the platform, once per key."""
    config = _make_platform_ppe_config(charged_event_counts={'search': 1_000_000})
    cm = ChargingManagerImplementation(config, mock_client)
    async with cm:
        result = await cm.charge('search', count=3, idempotency_key='key-1')
        assert result.charged_count == 0
        assert result.event_charge_limit_reached is True
        assert cm.get_charged_event_count('search') == 1_000_003

        repeated = await cm.charge('search', count=3, idempotency_key='key-1')
        assert repeated.charged_count == 0

    mock_client.run.return_value.charge.assert_awaited_once_with(
        'search', count=3, idempotency_key='key-1', request_id=None
    )


async def test_charge_over_budget_keeps_synthetic_events_local(mock_client: MagicMock) -> None:
    """A synthetic event over the budget is counted locally but never sent to the platform."""
    pricing_info = _make_ppe_pricing_info({'search': Decimal('1.00'), 'apify-default-dataset-item': Decimal('1.00')})
    config = _make_platform_ppe_config(
        actor_pricing_info=pricing_info,
        charged_event_counts={'search': 5},
        max_total_charge_usd=Decimal('3.00'),
    )
    cm = ChargingManagerImplementation(config, mock_client)
    async with cm:
        result = await cm.charge('apify-default-dataset-item', count=2)
        assert result.charged_count == 0
        assert cm.get_charged_event_count('apify-default-dataset-item') == 2

    mock_client.run.return_value.charge.assert_not_called()


async def test_multi_tenant_run_uses_effective_actor_pricing_and_requires_request_id(mock_client: MagicMock) -> None:
    """Test that a multi-tenant Server Actor run prices from the Actor's effective pricing and requires `request_id`."""

    def ppe(price: str, started_at: str) -> PayPerEventActorPricingInfo:
        info = _make_ppe_pricing_info({'search': Decimal(price)})
        return info.model_copy(update={'started_at': datetime.fromisoformat(started_at)})

    # The last entry is a scheduled future change, so the effective one is the latest that has already started.
    actor = MagicMock(
        pricing_infos=[
            ppe('1', '2020-01-01T00:00:00+00:00'),
            ppe('2', '2021-01-01T00:00:00+00:00'),
            ppe('3', '2999-01-01T00:00:00+00:00'),
        ]
    )
    run = MagicMock(standby=MagicMock(deployment='MULTI_TENANT_PAYING_USERS'), charged_event_counts={})
    charge_mock = AsyncMock()
    mock_client.run = MagicMock(return_value=MagicMock(get=AsyncMock(return_value=run), charge=charge_mock))
    mock_client.actor = MagicMock(return_value=MagicMock(get=AsyncMock(return_value=actor)))
    config = _make_config(is_at_home=True, actor_run_id='run-id', actor_id='actor-id')
    cm = ChargingManagerImplementation(config, mock_client)

    async with cm:
        pricing = cm.get_pricing_info()
        assert pricing.per_event_prices == {'search': Decimal(2)}
        assert pricing.max_total_charge_usd == Decimal('inf')

        for request_id in (None, ''):
            with pytest.raises(ValueError, match='request_id'):
                await cm.charge('search', request_id=request_id)
        charge_mock.assert_not_called()

        with pytest.raises(ValueError, match='synthetic'):
            await cm.charge('apify-default-dataset-item', request_id='some-request-id')

        result = await cm.charge('search', request_id='some-request-id')
        assert result.charged_count == 1
        charge_mock.assert_awaited_once_with('search', count=1, idempotency_key=None, request_id='some-request-id')


async def test_multi_tenant_run_sends_tier_priced_event(mock_client: MagicMock) -> None:
    """Test that a multi-tenant run sends a tier-priced event, which the platform prices by the caller's tier."""
    pricing_info = PayPerEventActorPricingInfo.model_validate(
        {
            'pricingModel': 'PAY_PER_EVENT',
            'apifyMarginPercentage': 0.0,
            'createdAt': '2024-01-01T00:00:00.000Z',
            'startedAt': '2024-01-01T00:00:00.000Z',
            'pricingPerEvent': {
                'actorChargeEvents': {
                    'tiered': {'eventTitle': 'Tiered event', 'eventDescription': '', 'eventTieredPricingUsd': {}},
                }
            },
        }
    )
    run = MagicMock(standby=MagicMock(deployment='MULTI_TENANT_PAYING_USERS'), charged_event_counts={})
    charge_mock = AsyncMock()
    mock_client.run = MagicMock(return_value=MagicMock(get=AsyncMock(return_value=run), charge=charge_mock))
    actor = MagicMock(pricing_infos=[pricing_info])
    mock_client.actor = MagicMock(return_value=MagicMock(get=AsyncMock(return_value=actor)))
    config = _make_config(is_at_home=True, actor_run_id='run-id', actor_id='actor-id')
    cm = ChargingManagerImplementation(config, mock_client)

    async with cm:
        result = await cm.charge('tiered', request_id='some-request-id')

    assert result.charged_count == 1
    charge_mock.assert_awaited_once_with('tiered', count=1, idempotency_key=None, request_id='some-request-id')


async def test_multi_tenant_run_leaves_counting_and_deduplication_to_the_platform(mock_client: MagicMock) -> None:
    """Test that multi-tenant charges keep no run-wide counts and send every caller's charge, even with a shared key."""
    # The run-wide counts mix all callers, so they must not show up as this run's counts.
    run = MagicMock(standby=MagicMock(deployment='MULTI_TENANT_PAYING_USERS'), charged_event_counts={'search': 7})
    charge_mock = AsyncMock()
    mock_client.run = MagicMock(return_value=MagicMock(get=AsyncMock(return_value=run), charge=charge_mock))
    actor = MagicMock(pricing_infos=[_make_ppe_pricing_info({'search': Decimal(1)})])
    mock_client.actor = MagicMock(return_value=MagicMock(get=AsyncMock(return_value=actor)))
    config = _make_config(is_at_home=True, actor_run_id='run-id', actor_id='actor-id')
    cm = ChargingManagerImplementation(config, mock_client)

    async with cm:
        for request_id in ('request-a', 'request-b'):
            result = await cm.charge('search', idempotency_key='shared-key', request_id=request_id)
            assert result.charged_count == 1

        assert charge_mock.await_count == 2
        assert cm.get_charged_event_count('search') == 0

    assert await (await KeyValueStore.open()).get_value(CHARGING_STATE_KEY) is None


async def test_multi_tenant_run_without_ppe_ignores_charge_without_request_id(mock_client: MagicMock) -> None:
    """Test that a multi-tenant Server Actor run without pay-per-event pricing ignores a charge with no `request_id`."""
    run = MagicMock(standby=MagicMock(deployment='MULTI_TENANT_PAYING_USERS'), charged_event_counts={})
    charge_mock = AsyncMock()
    mock_client.run = MagicMock(return_value=MagicMock(get=AsyncMock(return_value=run), charge=charge_mock))
    mock_client.actor = MagicMock(return_value=MagicMock(get=AsyncMock(return_value=MagicMock(pricing_infos=[]))))
    config = _make_config(is_at_home=True, actor_run_id='run-id', actor_id='actor-id')

    cm = ChargingManagerImplementation(config, mock_client)

    async with cm:
        assert (await cm.charge('search')).charged_count == 0
    charge_mock.assert_not_called()


def _make_platform_ppe_config(**kwargs: Any) -> Configuration:
    """Helper to create a platform PPE Configuration with charged event counts in the env var."""
    defaults: dict[str, Any] = {
        'is_at_home': True,
        'actor_run_id': 'test-run-id',
        'actor_pricing_info': _make_ppe_pricing_info(),
        'charged_event_counts': {'search': 1, 'scrape': 2},
        'max_total_charge_usd': Decimal('10.00'),
    }
    defaults.update(kwargs)
    return _make_config(**defaults)


async def test_persisted_counts_take_over_where_higher(mock_client: MagicMock) -> None:
    """A platform start takes the counts persisted by an earlier container where they exceed the env var's."""
    key_value_store = await KeyValueStore.open()
    await key_value_store.set_value(CHARGING_STATE_KEY, {'chargedEventCounts': {'search': 3, 'scrape': 1}})

    cm = ChargingManagerImplementation(_make_platform_ppe_config(), mock_client)
    async with cm:
        assert cm.get_charged_event_count('search') == 3
        assert cm.get_charged_event_count('scrape') == 2
        assert cm.calculate_total_charged_amount() == Decimal('0.13')
        assert cm.calculate_max_event_charge_count_within_limit('search') == 987


async def test_persisted_counts_are_read_from_legacy_key(mock_client: MagicMock) -> None:
    """Counts stored only under the legacy key are loaded and copied to the current key."""
    key_value_store = await KeyValueStore.open()
    await key_value_store.set_value(LEGACY_CHARGING_STATE_KEY, {'chargedEventCounts': {'search': 3, 'scrape': 1}})

    cm = ChargingManagerImplementation(_make_platform_ppe_config(), mock_client)
    async with cm:
        assert cm.get_charged_event_count('search') == 3
        assert cm.get_charged_event_count('scrape') == 2

    stored = await key_value_store.get_value(CHARGING_STATE_KEY)
    assert stored == {'chargedEventCounts': {'search': 3, 'scrape': 2}}


async def test_current_key_takes_precedence_over_legacy_key(mock_client: MagicMock) -> None:
    """Counts under the current key are used and the legacy record is ignored."""
    key_value_store = await KeyValueStore.open()
    await key_value_store.set_value(CHARGING_STATE_KEY, {'chargedEventCounts': {'search': 3}})
    await key_value_store.set_value(LEGACY_CHARGING_STATE_KEY, {'chargedEventCounts': {'search': 5}})

    cm = ChargingManagerImplementation(_make_platform_ppe_config(), mock_client)
    async with cm:
        assert cm.get_charged_event_count('search') == 3


async def test_charged_counts_are_persisted(mock_client: MagicMock) -> None:
    """Charges are written to the default key-value store on persist and once more on exit."""
    key_value_store = await KeyValueStore.open()
    cm = ChargingManagerImplementation(_make_platform_ppe_config(), mock_client)
    async with cm:
        await cm.charge('search', count=2)
        assert cm._charging_state is not None
        await cm._charging_state.persist_state()
        stored = await key_value_store.get_value(CHARGING_STATE_KEY)
        assert stored == {'chargedEventCounts': {'search': 3, 'scrape': 2}}

        await cm.charge('scrape')

    stored = await key_value_store.get_value(CHARGING_STATE_KEY)
    assert stored == {'chargedEventCounts': {'search': 3, 'scrape': 3}}


async def test_local_run_does_not_persist_counts(mock_client: MagicMock) -> None:
    """A local PPE run keeps its counts in memory only."""
    key_value_store = await KeyValueStore.open()
    cm = ChargingManagerImplementation(
        _make_platform_ppe_config(is_at_home=False, test_pay_per_event=True), mock_client
    )
    async with cm:
        await cm.charge('search')

    assert await key_value_store.get_value(CHARGING_STATE_KEY) is None


async def test_persist_state_event_persists_counts(mock_client: MagicMock) -> None:
    """The counts are written when the `PERSIST_STATE` event fires, which a reboot and a migration trigger."""
    key_value_store = await KeyValueStore.open()
    cm = ChargingManagerImplementation(_make_platform_ppe_config(), mock_client)
    async with cm:
        await cm.charge('search')

        event_manager = service_locator.get_event_manager()
        async with event_manager:
            event_manager.emit(event=Event.PERSIST_STATE, event_data=EventPersistStateData(is_migrating=True))
            await event_manager.wait_for_all_listeners_to_complete()

            # Checked inside the context, since leaving it emits one more `PERSIST_STATE` event.
            assert await key_value_store.get_value(CHARGING_STATE_KEY) == {
                'chargedEventCounts': {'search': 2, 'scrape': 2}
            }


async def test_malformed_persisted_state_is_reported(mock_client: MagicMock) -> None:
    """A malformed charging state record in the default key-value store fails the start with a clear error."""
    key_value_store = await KeyValueStore.open()
    await key_value_store.set_value(CHARGING_STATE_KEY, {'chargedEventCounts': 'not-a-mapping'})

    cm = ChargingManagerImplementation(_make_platform_ppe_config(), mock_client)
    with pytest.raises(ValueError, match='is malformed'):
        async with cm:
            pass


EVENT_NAMES = ['search', 'scrape', 'apify-default-dataset-item']

EVENT_PRICES = st.dictionaries(
    st.sampled_from(EVENT_NAMES), st.decimals(min_value=0, max_value=10, places=5), min_size=1
)
"""Event prices of up to 5 decimal places, some of them zero. A local run prices an event without a price at $1."""

BUDGETS = st.decimals(min_value=0, max_value=1000, places=2)

CHARGED_COUNTS = st.dictionaries(st.sampled_from(EVENT_NAMES), st.integers(min_value=0, max_value=10_000))


def local_event_price(prices: dict[str, Decimal], event_name: str) -> Decimal:
    """Return the price of an event in a local run, where an event without a price costs $1."""
    return prices.get(event_name, Decimal(1))


def assert_count_is_the_most_that_fits(count: int | None, price: Decimal, remaining_budget: Decimal) -> None:
    """Assert that `count` events of `price` fit in the remaining budget, and one more event would not."""
    if not price:
        assert count is None
        return
    assert count is not None
    assert count * price <= max(remaining_budget, Decimal(0))
    assert (count + 1) * price > remaining_budget


@settings(max_examples=100, deadline=None)
@given(
    prices=EVENT_PRICES,
    max_total_charge_usd=BUDGETS,
    charges=st.lists(st.tuples(st.sampled_from(EVENT_NAMES), st.integers(min_value=0, max_value=1000)), max_size=8),
)
async def test_charges_report_the_most_events_that_fit_the_budget(
    prices: dict[str, Decimal], max_total_charge_usd: Decimal, charges: list[tuple[str, int]]
) -> None:
    """Each charge reports as many of its events as fit the remaining budget, and counts all of them."""
    config = _make_config(
        test_pay_per_event=True,
        actor_pricing_info=_make_ppe_pricing_info(prices),
        charged_event_counts={},
        max_total_charge_usd=max_total_charge_usd,
    )
    cm = ChargingManagerImplementation(config, MagicMock())

    async with cm:
        for event_name, count in charges:
            price = local_event_price(prices, event_name)
            remaining_budget = max_total_charge_usd - cm.calculate_total_charged_amount()
            counted_before = cm.get_charged_event_count(event_name)

            result = await cm.charge(event_name, count=count)

            if count * price <= remaining_budget or not price:
                assert result.charged_count == count
            else:
                assert_count_is_the_most_that_fits(result.charged_count, price, remaining_budget)
            assert cm.get_charged_event_count(event_name) == counted_before + count
            remaining_after = max_total_charge_usd - cm.calculate_total_charged_amount()
            for chargeable_event, chargeable_count in result.chargeable_within_limit.items():
                price_of_chargeable = local_event_price(prices, chargeable_event)
                assert_count_is_the_most_that_fits(chargeable_count, price_of_chargeable, remaining_after)


@settings(max_examples=200, deadline=None)
@given(
    prices=EVENT_PRICES,
    max_total_charge_usd=BUDGETS,
    charged_event_counts=CHARGED_COUNTS,
    items_count=st.integers(min_value=0, max_value=10_000),
    event_name=st.sampled_from(['search', 'scrape']),
    is_default_dataset=st.booleans(),
)
async def test_push_data_limit_pushes_the_most_items_that_fit_the_budget(
    *,
    prices: dict[str, Decimal],
    max_total_charge_usd: Decimal,
    charged_event_counts: dict[str, int],
    items_count: int,
    event_name: str,
    is_default_dataset: bool,
) -> None:
    """The push limit allows the most items that fit the budget, plus one item while the budget is not exceeded."""
    config = _make_config(
        test_pay_per_event=True,
        actor_pricing_info=_make_ppe_pricing_info(prices),
        charged_event_counts=charged_event_counts,
        max_total_charge_usd=max_total_charge_usd,
    )
    cm = ChargingManagerImplementation(config, MagicMock())

    async with cm:
        remaining_budget = max_total_charge_usd - cm.calculate_total_charged_amount()
        limit = cm.compute_push_data_limit(items_count, event_name, is_default_dataset=is_default_dataset)

    item_price = local_event_price(prices, event_name)
    if is_default_dataset:
        item_price += local_event_price(prices, 'apify-default-dataset-item')

    assert 0 <= limit <= items_count
    if not item_price:
        assert limit == items_count
        return
    assert limit == items_count or (limit + 1) * item_price > remaining_budget
    assert limit * item_price <= max(remaining_budget, Decimal(0)) or (limit == 1 and remaining_budget >= 0)
    if items_count and remaining_budget >= 0:
        assert limit >= 1
