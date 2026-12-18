from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest
from werkzeug import Response as WerkzeugResponse

from apify_client._models import ListOfKeys
from tests.unit.storage_clients._fake_api import (
    api_configuration,
    collection_path,
    not_found_payload,
    storage_path,
    storage_payload,
)

from apify.storage_clients._apify._key_value_store_client import ApifyKeyValueStoreClient

if TYPE_CHECKING:
    from pytest_httpserver import HTTPServer
    from werkzeug import Request as WerkzeugRequest


def _make_kvs_client(
    api_client: AsyncMock | None = None,
    **kwargs: Any,
) -> tuple[ApifyKeyValueStoreClient, AsyncMock]:
    """Create an ApifyKeyValueStoreClient with a mocked API client."""
    if api_client is None:
        api_client = AsyncMock()

    return ApifyKeyValueStoreClient(
        api_client=api_client,
        lock=asyncio.Lock(),
        **kwargs,
    ), api_client


async def test_drop_calls_api_delete() -> None:
    """Test that drop() delegates to the API client."""
    client, api_client = _make_kvs_client()
    await client.drop()
    api_client.delete.assert_awaited_once()


async def test_delete_value_calls_api_delete_record() -> None:
    """Test that delete_value() delegates to the API client."""
    client, api_client = _make_kvs_client()
    await client.delete_value(key='my-key')
    api_client.delete_record.assert_awaited_once_with(key='my-key')


async def test_record_exists_delegates_to_api() -> None:
    """Test that record_exists() delegates to the API client."""
    api_client = AsyncMock()
    api_client.record_exists = AsyncMock(return_value=True)
    client, api_client = _make_kvs_client(api_client=api_client)
    result = await client.record_exists(key='existing-key')
    assert result is True
    api_client.record_exists.assert_awaited_once_with(key='existing-key')


async def test_iterate_keys_single_page() -> None:
    """Test iterating keys with a single page of results."""
    api_client = AsyncMock()
    api_client.list_keys = AsyncMock(
        return_value=ListOfKeys.model_validate(
            {
                'items': [
                    {'key': 'key1', 'size': 100, 'recordPublicUrl': 'https://example.com/key1'},
                    {'key': 'key2', 'size': 200, 'recordPublicUrl': 'https://example.com/key2'},
                ],
                'count': 2,
                'limit': 1000,
                'isTruncated': False,
                'nextExclusiveStartKey': None,
            }
        )
    )
    client, _ = _make_kvs_client(api_client=api_client)

    keys = [item async for item in client.iterate_keys()]
    assert len(keys) == 2
    assert keys[0].key == 'key1'
    assert keys[1].key == 'key2'


async def test_iterate_keys_with_limit() -> None:
    """Test that iterate_keys respects the limit parameter."""
    api_client = AsyncMock()
    api_client.list_keys = AsyncMock(
        return_value=ListOfKeys.model_validate(
            {
                'items': [
                    {'key': f'key{i}', 'size': 100, 'recordPublicUrl': f'https://example.com/key{i}'} for i in range(5)
                ],
                'count': 5,
                'limit': 1000,
                'isTruncated': True,
                'nextExclusiveStartKey': 'key4',
            }
        )
    )
    client, _ = _make_kvs_client(api_client=api_client)

    keys = [item async for item in client.iterate_keys(limit=3)]
    assert len(keys) == 3


async def test_iterate_keys_pagination() -> None:
    """Test that iterate_keys handles pagination across multiple pages."""
    page1 = ListOfKeys.model_validate(
        {
            'items': [{'key': 'key1', 'size': 100, 'recordPublicUrl': 'https://example.com/key1'}],
            'count': 1,
            'limit': 1000,
            'isTruncated': True,
            'nextExclusiveStartKey': 'key1',
        }
    )
    page2 = ListOfKeys.model_validate(
        {
            'items': [{'key': 'key2', 'size': 200, 'recordPublicUrl': 'https://example.com/key2'}],
            'count': 1,
            'limit': 1000,
            'isTruncated': False,
            'nextExclusiveStartKey': None,
        }
    )
    api_client = AsyncMock()
    api_client.list_keys = AsyncMock(side_effect=[page1, page2])
    client, _ = _make_kvs_client(api_client=api_client)

    keys = [item async for item in client.iterate_keys()]
    assert len(keys) == 2
    assert keys[0].key == 'key1'
    assert keys[1].key == 'key2'
    assert api_client.list_keys.await_count == 2


async def test_purge_raises_not_implemented() -> None:
    """Test that purge() raises NotImplementedError."""
    client, _ = _make_kvs_client()
    with pytest.raises(NotImplementedError, match='Purging key-value stores is not supported'):
        await client.purge()


async def _open_served_kvs(httpserver: HTTPServer, **metadata_fields: Any) -> ApifyKeyValueStoreClient:
    """Open the key-value store `kvs-id` by name, served by the `httpserver` with the given metadata fields."""
    payload = storage_payload('KeyValueStore', 'kvs-id', name='my-kvs', **metadata_fields)
    httpserver.expect_request(
        collection_path('KeyValueStore'), method='POST', query_string={'name': 'my-kvs'}
    ).respond_with_json(payload, status=201)
    httpserver.expect_request(storage_path('KeyValueStore', 'kvs-id'), method='GET').respond_with_json(payload)
    return await ApifyKeyValueStoreClient.open(
        id=None, name='my-kvs', alias=None, configuration=api_configuration(httpserver)
    )


async def test_get_metadata_reads_kvs_from_api(httpserver: HTTPServer) -> None:
    """Key-value store metadata, including the URL signing key, is read from the API."""
    client = await _open_served_kvs(httpserver, urlSigningSecretKey='signing-key')

    metadata = await client.get_metadata()

    assert metadata.id == 'kvs-id'
    assert metadata.name == 'my-kvs'
    assert metadata.url_signing_secret_key == 'signing-key'


async def test_get_metadata_raises_when_kvs_is_missing() -> None:
    """Metadata of a key-value store that the API no longer returns raises `ValueError`."""
    client, api_client = _make_kvs_client()
    api_client.get.return_value = None

    with pytest.raises(ValueError, match='Failed to retrieve key-value store metadata'):
        await client.get_metadata()


async def test_set_value_then_get_value_round_trips_record(httpserver: HTTPServer) -> None:
    """A value stored with its content type is read back as a record with the same value and content type."""
    client = await _open_served_kvs(httpserver)
    records: dict[str, tuple[bytes, str]] = {}

    def put_record(request: WerkzeugRequest) -> WerkzeugResponse:
        records[request.path] = (request.get_data(), request.content_type or '')
        return WerkzeugResponse(status=201)

    def get_record(request: WerkzeugRequest) -> WerkzeugResponse:
        body, content_type = records[request.path]
        return WerkzeugResponse(body, content_type=content_type)

    record_path = f'{storage_path("KeyValueStore", "kvs-id")}/records/my-key'
    httpserver.expect_request(record_path, method='PUT').respond_with_handler(put_record)
    httpserver.expect_request(record_path, method='GET').respond_with_handler(get_record)

    await client.set_value(key='my-key', value={'answer': 42}, content_type='application/json')
    record = await client.get_value(key='my-key')

    assert record is not None
    assert record.key == 'my-key'
    assert record.value == {'answer': 42}
    assert record.content_type.startswith('application/json')


async def test_get_value_returns_none_for_missing_record(httpserver: HTTPServer) -> None:
    """Reading a key that has no record returns `None`."""
    client = await _open_served_kvs(httpserver)
    httpserver.expect_request(
        f'{storage_path("KeyValueStore", "kvs-id")}/records/missing-key', method='GET'
    ).respond_with_json(not_found_payload(), status=404)

    assert await client.get_value(key='missing-key') is None


@pytest.mark.parametrize(
    ('metadata_fields', 'is_signed'),
    [
        pytest.param({}, False, id='unsigned'),
        pytest.param({'urlSigningSecretKey': 'signing-key'}, True, id='signed'),
    ],
)
async def test_get_public_url_points_to_the_record(
    httpserver: HTTPServer,
    metadata_fields: dict[str, Any],
    *,
    is_signed: bool,
) -> None:
    """The public URL of a record points to it on the public API and is signed when the store has a signing key."""
    client = await _open_served_kvs(httpserver, **metadata_fields)
    public_api_url = httpserver.url_for('/').removesuffix('/')

    url = await client.get_public_url(key='my-key')

    assert url.startswith(f'{public_api_url}/v2/key-value-stores/kvs-id/records/my-key')
    assert ('signature=' in url) is is_signed
