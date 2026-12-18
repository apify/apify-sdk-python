"""Helpers for serving Apify API responses from the `httpserver` fixture."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

from apify._configuration import Configuration

if TYPE_CHECKING:
    from pytest_httpserver import HTTPServer

StorageType = Literal['Dataset', 'KeyValueStore', 'RequestQueue']

_COLLECTION_PATHS: dict[StorageType, str] = {
    'Dataset': '/v2/datasets',
    'KeyValueStore': '/v2/key-value-stores',
    'RequestQueue': '/v2/request-queues',
}

_TIMESTAMP = '2026-01-01T00:00:00.000Z'


def api_configuration(httpserver: HTTPServer, **kwargs: Any) -> Configuration:
    """Build a configuration whose API URLs point to the `httpserver`."""
    api_url = httpserver.url_for('/').removesuffix('/')
    return Configuration(token='test-token', api_base_url=api_url, api_public_base_url=api_url, **kwargs)


def collection_path(storage_type: StorageType) -> str:
    """Return the API path of the collection of the given storage type."""
    return _COLLECTION_PATHS[storage_type]


def storage_path(storage_type: StorageType, storage_id: str) -> str:
    """Return the API path of a single storage."""
    return f'{_COLLECTION_PATHS[storage_type]}/{storage_id}'


def storage_payload(storage_type: StorageType, storage_id: str, *, name: str | None = None, **fields: Any) -> dict:
    """Build the API response for a storage, with the fields the client models require."""
    data: dict[str, Any] = {
        'id': storage_id,
        'name': name,
        'userId': 'test-user-id',
        'createdAt': _TIMESTAMP,
        'modifiedAt': _TIMESTAMP,
        'accessedAt': _TIMESTAMP,
        'consoleUrl': f'https://console.apify.com/storage/{storage_id}',
    }
    if storage_type == 'Dataset':
        data |= {'itemCount': 0, 'cleanItemCount': 0}
    if storage_type == 'RequestQueue':
        data |= {
            'totalRequestCount': 0,
            'handledRequestCount': 0,
            'pendingRequestCount': 0,
            'hadMultipleClients': False,
        }
    return {'data': data | fields}


def not_found_payload() -> dict:
    """Build the API response for a missing resource."""
    return {'error': {'type': 'record-not-found', 'message': 'Record not found'}}
