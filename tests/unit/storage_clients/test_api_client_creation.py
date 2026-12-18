from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, Any

import brotli
import pytest
from werkzeug import Response as WerkzeugResponse

from tests.unit.storage_clients._fake_api import (
    api_configuration,
    collection_path,
    not_found_payload,
    storage_path,
    storage_payload,
)

from apify import Actor
from apify._configuration import Configuration
from apify.storage_clients._apify._api_client_creation import _create_api_client, create_storage_api_client

if TYPE_CHECKING:
    from collections.abc import Callable

    from pytest_httpserver import HTTPServer
    from werkzeug import Request, Response

    from apify_client import ApifyClientAsync
    from tests.unit.storage_clients._fake_api import StorageType


def test_create_api_client_without_token() -> None:
    """Test that _create_api_client raises ValueError when no token is set."""
    config = Configuration(token=None)
    with pytest.raises(ValueError, match='requires a valid token'):
        _create_api_client(config)


def test_create_api_client_without_api_url() -> None:
    """Test that _create_api_client raises ValueError when API URL is empty."""
    config = Configuration(token='test-token')
    # Force the api_base_url to be empty
    object.__setattr__(config, 'api_base_url', '')
    with pytest.raises(ValueError, match='requires a valid API URL'):
        _create_api_client(config)


def test_create_api_client_without_public_api_url() -> None:
    """Test that _create_api_client raises ValueError when public API URL is empty."""
    config = Configuration(token='test-token')
    object.__setattr__(config, 'api_public_base_url', '')
    with pytest.raises(ValueError, match='requires a valid API public base URL'):
        _create_api_client(config)


async def test_create_storage_multiple_identifiers() -> None:
    """Test that create_storage_api_client raises ValueError for multiple identifiers."""
    config = Configuration(token='test-token')
    with pytest.raises(ValueError, match='Only one of'):
        await create_storage_api_client(
            storage_type='Dataset',
            configuration=config,
            id='some-id',
            name='some-name',
        )


async def test_create_storage_unknown_type() -> None:
    """Test that create_storage_api_client raises ValueError for unknown storage type."""
    config = Configuration(token='test-token')
    with pytest.raises(ValueError, match='Unknown storage type'):
        await create_storage_api_client(  # ty: ignore[no-matching-overload]
            storage_type='UnknownType',
            configuration=config,
        )


def _client_from_configuration(api_url: str) -> ApifyClientAsync:
    """Build an API client the way storage clients do, via `_create_api_client`."""
    config = Configuration(token='test-token', api_base_url=api_url, api_public_base_url=api_url)
    return _create_api_client(config)


def _client_from_new_client(api_url: str) -> ApifyClientAsync:
    """Build an API client the way user code does, via `Actor.new_client`."""
    return Actor.new_client(token='test-token', api_url=api_url)


@pytest.mark.parametrize(
    'client_factory',
    [
        pytest.param(_client_from_configuration, id='storage-api-client'),
        pytest.param(_client_from_new_client, id='actor-new-client'),
    ],
)
async def test_sdk_client_compresses_request_body_with_brotli(
    httpserver: HTTPServer,
    client_factory: Callable[[str], ApifyClientAsync],
) -> None:
    """API clients created by the SDK compress request bodies with brotli (Content-Encoding: br)."""
    api_url = str(httpserver.url_for('/')).removesuffix('/')
    client = client_factory(api_url)

    captured: dict[str, Any] = {}

    def request_handler(request: Request, response: Response) -> Response:
        captured['content_encoding'] = request.headers.get('Content-Encoding')
        captured['body'] = request.get_data()
        return response

    httpserver.expect_request('/v2/datasets/test-dataset/items', method='POST').with_post_hook(
        request_handler
    ).respond_with_json({'data': {}}, status=201)

    # The client leaves bodies under 1 KiB uncompressed, so the payload has to be large enough to cross that
    # threshold for `Content-Encoding` to be set at all.
    items = [{'index': i, 'payload': 'x' * 100} for i in range(20)]
    await client.dataset(dataset_id='test-dataset').push_items(items)

    assert captured['content_encoding'] == 'br'
    # The body must be genuinely brotli-compressed and round-trip back to the original items.
    assert json.loads(brotli.decompress(captured['body'])) == items


_STORAGE_TYPES = [
    pytest.param('Dataset', id='dataset'),
    pytest.param('KeyValueStore', id='key-value-store'),
    pytest.param('RequestQueue', id='request-queue'),
]

_DEFAULT_ID_FIELDS: dict[StorageType, str] = {
    'Dataset': 'default_dataset_id',
    'KeyValueStore': 'default_key_value_store_id',
    'RequestQueue': 'default_request_queue_id',
}


def _requests_made(httpserver: HTTPServer) -> list[tuple[str, str]]:
    """List the method and path of each request the `httpserver` received."""
    return [(request.method, request.path) for request, _response in httpserver.log]


@pytest.mark.parametrize('storage_type', _STORAGE_TYPES)
async def test_open_by_id_returns_client_for_that_storage(httpserver: HTTPServer, storage_type: StorageType) -> None:
    """Opening a storage by ID checks that it exists and returns a client for that ID."""
    httpserver.expect_request(storage_path(storage_type, 'existing-id'), method='GET').respond_with_json(
        storage_payload(storage_type, 'existing-id')
    )

    client = await create_storage_api_client(
        storage_type=storage_type, configuration=api_configuration(httpserver), id='existing-id'
    )

    assert client.resource_id == 'existing-id'
    assert _requests_made(httpserver) == [('GET', storage_path(storage_type, 'existing-id'))]


@pytest.mark.parametrize('storage_type', _STORAGE_TYPES)
async def test_open_by_unknown_id_raises(httpserver: HTTPServer, storage_type: StorageType) -> None:
    """Opening a storage by an ID that does not exist raises `ValueError`."""
    httpserver.expect_request(storage_path(storage_type, 'missing-id'), method='GET').respond_with_json(
        not_found_payload(), status=404
    )

    with pytest.raises(ValueError, match=f'Opening {storage_type} with id=missing-id failed'):
        await create_storage_api_client(
            storage_type=storage_type, configuration=api_configuration(httpserver), id='missing-id'
        )


@pytest.mark.parametrize('storage_type', _STORAGE_TYPES)
async def test_open_by_name_gets_or_creates_named_storage(httpserver: HTTPServer, storage_type: StorageType) -> None:
    """Opening a storage by name gets or creates the named storage and returns a client for its ID."""
    httpserver.expect_request(
        collection_path(storage_type), method='POST', query_string={'name': 'my-storage'}
    ).respond_with_json(storage_payload(storage_type, 'named-id', name='my-storage'), status=201)

    client = await create_storage_api_client(
        storage_type=storage_type, configuration=api_configuration(httpserver), name='my-storage'
    )

    assert client.resource_id == 'named-id'


@pytest.mark.parametrize('storage_type', _STORAGE_TYPES)
async def test_open_default_storage_uses_configured_id(httpserver: HTTPServer, storage_type: StorageType) -> None:
    """Without an identifier, the default storage ID from the configuration is opened when it exists."""
    httpserver.expect_request(storage_path(storage_type, 'default-id'), method='GET').respond_with_json(
        storage_payload(storage_type, 'default-id')
    )
    configuration = api_configuration(httpserver, **{_DEFAULT_ID_FIELDS[storage_type]: 'default-id'})

    client = await create_storage_api_client(storage_type=storage_type, configuration=configuration)

    assert client.resource_id == 'default-id'
    assert _requests_made(httpserver) == [('GET', storage_path(storage_type, 'default-id'))]


@pytest.mark.parametrize('storage_type', _STORAGE_TYPES)
async def test_open_default_storage_creates_it_when_missing(httpserver: HTTPServer, storage_type: StorageType) -> None:
    """A configured default storage that does not exist is replaced by a newly created unnamed storage."""
    httpserver.expect_request(storage_path(storage_type, 'default-id'), method='GET').respond_with_json(
        not_found_payload(), status=404
    )
    httpserver.expect_request(collection_path(storage_type), method='POST').respond_with_json(
        storage_payload(storage_type, 'created-id'), status=201
    )
    configuration = api_configuration(httpserver, **{_DEFAULT_ID_FIELDS[storage_type]: 'default-id'})

    client = await create_storage_api_client(storage_type=storage_type, configuration=configuration)

    assert client.resource_id == 'created-id'


@pytest.mark.parametrize('storage_type', _STORAGE_TYPES)
async def test_open_without_default_id_reuses_one_unnamed_storage(
    httpserver: HTTPServer,
    storage_type: StorageType,
) -> None:
    """Without any identifier or default ID, one unnamed storage is created and reopened by later calls."""
    httpserver.expect_request(collection_path(storage_type), method='POST').respond_with_json(
        storage_payload(storage_type, 'unnamed-id'), status=201
    )
    httpserver.expect_request(storage_path(storage_type, 'unnamed-id'), method='GET').respond_with_json(
        storage_payload(storage_type, 'unnamed-id')
    )
    configuration = api_configuration(httpserver)

    first = await create_storage_api_client(storage_type=storage_type, configuration=configuration)
    second = await create_storage_api_client(storage_type=storage_type, configuration=configuration)

    assert first.resource_id == 'unnamed-id'
    assert second.resource_id == 'unnamed-id'
    assert _requests_made(httpserver) == [
        ('POST', collection_path(storage_type)),
        ('GET', storage_path(storage_type, 'unnamed-id')),
    ]


async def test_open_by_alias_creates_new_storage_when_aliased_one_was_deleted(httpserver: HTTPServer) -> None:
    """An alias whose storage was deleted resolves to a newly created unnamed storage."""
    httpserver.expect_oneshot_request(collection_path('Dataset'), method='POST').respond_with_json(
        storage_payload('Dataset', 'first-id'), status=201
    )
    httpserver.expect_oneshot_request(collection_path('Dataset'), method='POST').respond_with_json(
        storage_payload('Dataset', 'second-id'), status=201
    )
    httpserver.expect_request(storage_path('Dataset', 'first-id'), method='GET').respond_with_json(
        not_found_payload(), status=404
    )
    configuration = api_configuration(httpserver)

    first = await create_storage_api_client(storage_type='Dataset', configuration=configuration, alias='my-alias')
    second = await create_storage_api_client(storage_type='Dataset', configuration=configuration, alias='my-alias')

    assert first.resource_id == 'first-id'
    assert second.resource_id == 'second-id'


@pytest.mark.parametrize(
    ('actor_run_id', 'expected_client_key'),
    [
        pytest.param('run-id', 'run-id', id='run-id'),
        pytest.param('r' * 40, 'r' * 32, id='long-run-id-truncated'),
    ],
)
async def test_request_queue_client_key_comes_from_actor_run_id(
    httpserver: HTTPServer,
    actor_run_id: str,
    expected_client_key: str,
) -> None:
    """The RQ client key is the Actor run ID, cut to the 32 characters the API accepts."""
    httpserver.expect_request(storage_path('RequestQueue', 'rq-id'), method='GET').respond_with_json(
        storage_payload('RequestQueue', 'rq-id')
    )
    configuration = api_configuration(httpserver, actor_run_id=actor_run_id)

    client = await create_storage_api_client(storage_type='RequestQueue', configuration=configuration, id='rq-id')

    assert client.client_key == expected_client_key


async def test_request_queue_client_key_is_random_outside_actor_run(httpserver: HTTPServer) -> None:
    """Without an Actor run ID, each RQ client gets a different random 32-character client key."""
    httpserver.expect_request(storage_path('RequestQueue', 'rq-id'), method='GET').respond_with_json(
        storage_payload('RequestQueue', 'rq-id')
    )
    configuration = api_configuration(httpserver, actor_run_id=None)

    first = await create_storage_api_client(storage_type='RequestQueue', configuration=configuration, id='rq-id')
    second = await create_storage_api_client(storage_type='RequestQueue', configuration=configuration, id='rq-id')

    assert first.client_key is not None
    assert second.client_key is not None
    assert len(first.client_key) == 32
    assert first.client_key != second.client_key


async def test_open_by_alias_on_platform_stores_mapping_in_default_kvs(httpserver: HTTPServer) -> None:
    """On the platform, a new alias is written to the default key-value store, so later runs resolve it."""
    records_path = storage_path('KeyValueStore', 'default-kvs-id') + '/records'
    stored: dict[str, Any] = {}

    def store_record(request: Request) -> Response:
        stored['mapping'] = request.get_json()
        return WerkzeugResponse(status=201)

    httpserver.expect_request(f'{records_path}/APIFY_STORAGE_ALIASES_MAPPING', method='GET').respond_with_json(
        not_found_payload(), status=404
    )
    httpserver.expect_request(f'{records_path}/__STORAGE_ALIASES_MAPPING', method='GET').respond_with_json(
        not_found_payload(), status=404
    )
    httpserver.expect_request(f'{records_path}/APIFY_STORAGE_ALIASES_MAPPING', method='PUT').respond_with_handler(
        store_record
    )
    httpserver.expect_request(collection_path('Dataset'), method='POST').respond_with_json(
        storage_payload('Dataset', 'aliased-id'), status=201
    )
    configuration = api_configuration(httpserver, is_at_home=True, default_key_value_store_id='default-kvs-id')

    client = await create_storage_api_client(storage_type='Dataset', configuration=configuration, alias='my-alias')

    assert client.resource_id == 'aliased-id'
    (stored_key,) = stored['mapping']
    assert stored_key.startswith('Dataset,my-alias,')
    assert stored['mapping'][stored_key] == 'aliased-id'


async def test_open_by_alias_on_platform_survives_failed_mapping_write(
    httpserver: HTTPServer,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A failure to write the alias mapping is logged as a warning and the new storage is still returned."""
    records_path = storage_path('KeyValueStore', 'default-kvs-id') + '/records'
    httpserver.expect_request(f'{records_path}/APIFY_STORAGE_ALIASES_MAPPING', method='GET').respond_with_json(
        {'some-key': 'some-id'}
    )
    httpserver.expect_request(f'{records_path}/APIFY_STORAGE_ALIASES_MAPPING', method='PUT').respond_with_json(
        {'error': {'type': 'insufficient-permissions', 'message': 'Not allowed'}}, status=403
    )
    httpserver.expect_request(collection_path('Dataset'), method='POST').respond_with_json(
        storage_payload('Dataset', 'aliased-id'), status=201
    )
    configuration = api_configuration(httpserver, is_at_home=True, default_key_value_store_id='default-kvs-id')

    with caplog.at_level(logging.WARNING, logger='apify.storage_clients._apify._alias_resolving'):
        client = await create_storage_api_client(storage_type='Dataset', configuration=configuration, alias='my-alias')

    assert client.resource_id == 'aliased-id'
    assert any(message.startswith('Error storing alias mapping for my-alias') for message in caplog.messages)
