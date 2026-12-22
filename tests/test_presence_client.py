import asyncio
import json
import os
import unittest
from unittest.mock import patch

import httpx

with patch.dict(os.environ, {
    'ENV_MODE': 'test', 'SECRET_KEY': 'test-key', 'DATABASE_URL': 'postgresql://test:test@localhost/test',
    **{f'R2_{name}': 'test' for name in ('ACCESS_KEY', 'SECRET_KEY', 'ACCOUNT_ID', 'BUCKET_NAME', 'ENDPOINT', 'PUBLIC_DOMAIN')},
}):
    import presence_client


class PresenceClientTests(unittest.TestCase):
    def lookup(self, handler):
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        with (
            patch.object(presence_client, 'ADMIN_PRESENCE_API_BASE_URL', 'https://api.test'),
            patch.object(presence_client.httpx, 'AsyncClient', return_value=client),
        ):
            return asyncio.run(presence_client.get_online_statuses([1, 2, 3, 4, 5, 6, 0, None]))

    def test_maps_known_codes_without_assuming_missing_or_invalid_means_offline(self):
        def handler(request):
            self.assertEqual(request.url.path, '/api/presence')
            self.assertNotIn('authorization', request.headers)
            self.assertEqual(json.loads(request.content)['user_ids'], [1, 2, 3, 4, 5, 6])
            return httpx.Response(200, json={'statuses': {'1': 0, '2': 1, '3': 3, '4': 4, '5': True, '8': 2}})

        self.assertEqual(self.lookup(handler), {
            1: ('在线', 'success'), 2: ('离线', 'secondary'), 3: ('忙碌', 'warning'), 4: ('推送可达', 'primary'),
        })

    def test_http_errors_and_bad_payloads_are_non_fatal(self):
        for response in (httpx.Response(503), httpx.Response(200, json={'statuses': []})):
            with self.subTest(response=response):
                self.assertEqual(self.lookup(lambda _: response), {})

    def test_summary_passes_filters_and_does_not_turn_invalid_counts_into_zero(self):
        def handler(request):
            self.assertEqual(request.method, 'GET')
            self.assertEqual(request.url.path, '/api/presence/summary')
            self.assertEqual(dict(request.url.params), {'package': 'example.alpha', 'country': 'US'})
            return httpx.Response(200, json={'online_users': 2, 'online_anchors': 0, 'matchable': 'invalid'})

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        with (
            patch.object(presence_client, 'ADMIN_PRESENCE_API_BASE_URL', 'https://api.test'),
            patch.object(presence_client.httpx, 'AsyncClient', return_value=client),
        ):
            counts = asyncio.run(presence_client.get_presence_summary('example.alpha', 'US'))
        self.assertEqual(counts, {'online_users': 2, 'online_anchors': 0})

    def test_unconfigured_service_skips_lookup(self):
        with (
            patch.object(presence_client, 'ADMIN_PRESENCE_API_BASE_URL', ''),
            patch.object(presence_client.httpx, 'AsyncClient') as client,
        ):
            self.assertEqual(asyncio.run(presence_client.get_online_statuses([1])), {})
            client.assert_not_called()
