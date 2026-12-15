import os
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings
from django.test import RequestFactory
from django.http import HttpResponse
from django.core.cache import cache
from django.urls import Resolver404, resolve

from blog.env import env_bool, env_list
from blog.middleware import PublicAntiScrapeMiddleware, RequestIdMiddleware
from blog.request_utils import get_client_ip


class EnvironmentParsingTests(SimpleTestCase):
    def test_env_bool_parses_false_values(self):
        with patch.dict(os.environ, {'FEATURE_FLAG': 'false'}):
            self.assertFalse(env_bool('FEATURE_FLAG', True))

    def test_env_bool_uses_default_when_missing(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertTrue(env_bool('FEATURE_FLAG', True))

    def test_env_list_trims_and_ignores_empty_items(self):
        with patch.dict(os.environ, {'HOSTS': 'blog.example.com, api.example.com, '}):
            self.assertEqual(
                env_list('HOSTS'),
                ['blog.example.com', 'api.example.com'],
            )


@override_settings(MIDDLEWARE=[])
class ProductionUrlTests(SimpleTestCase):
    def test_api_root_does_not_expose_router_index(self):
        response = self.client.get('/api/')

        self.assertEqual(response.status_code, 404)

    def test_api_child_routes_remain_available(self):
        response = self.client.get('/api/users/')

        self.assertEqual(response.status_code, 401)

    def test_public_blog_api_has_api_prefix_alias(self):
        match = resolve('/api/blog/tags/')

        self.assertEqual(match.url_name, 'api-blog-tags')

    def test_debug_url_is_not_public(self):
        with self.assertRaises(Resolver404):
            resolve('/debug/urls/')

    def test_blog_test_url_is_not_public(self):
        with self.assertRaises(Resolver404):
            resolve('/blog/test/')


class RequestIdMiddlewareTests(SimpleTestCase):
    def setUp(self):
        cache.clear()
        self.factory = RequestFactory()
        self.middleware = RequestIdMiddleware(lambda request: HttpResponse())

    def test_generated_request_id_is_available_to_errors_and_response(self):
        request = self.factory.get('/api/dynamics/')

        self.middleware.process_request(request)
        response = self.middleware.process_response(request, HttpResponse())

        self.assertTrue(request.request_id)
        self.assertEqual(response['X-Request-ID'], request.request_id)

    def test_duplicate_mutation_is_rejected_atomically(self):
        first = self.factory.post('/api/dynamics/', HTTP_X_REQUEST_ID='same-request')
        duplicate = self.factory.post('/api/dynamics/', HTTP_X_REQUEST_ID='same-request')

        self.assertIsNone(self.middleware.process_request(first))
        response = self.middleware.process_request(duplicate)

        self.assertEqual(response.status_code, 409)

    def test_server_error_releases_idempotency_key_for_retry(self):
        request = self.factory.post('/api/dynamics/', HTTP_X_REQUEST_ID='retry-me')

        self.assertIsNone(self.middleware.process_request(request))
        self.middleware.process_response(request, HttpResponse(status=500))

        # 业务没执行成功（5xx）：同一 X-Request-ID 重试不应再被 409 挡住
        self.assertIsNone(self.middleware.process_request(request))


class ClientIpTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def test_untrusted_forwarded_header_cannot_spoof_client_ip(self):
        request = self.factory.get(
            '/api/stats/',
            REMOTE_ADDR='198.51.100.10',
            HTTP_X_FORWARDED_FOR='203.0.113.99',
        )

        self.assertEqual(get_client_ip(request), '198.51.100.10')

    def test_trusted_local_proxy_uses_last_forwarded_hop(self):
        # nginx 以 $proxy_add_x_forwarded_for 把真实来源追加在末尾，
        # 前面的条目来自客户端自报、可任意伪造，只有最后一跳可信。
        request = self.factory.get(
            '/api/stats/',
            REMOTE_ADDR='127.0.0.1',
            HTTP_X_FORWARDED_FOR='203.0.113.99, 198.51.100.77',
        )

        self.assertEqual(get_client_ip(request), '198.51.100.77')

    def test_trusted_local_proxy_ignores_spoofed_forwarded_chain(self):
        # 客户端伪造整条链：nginx 追加真实 IP 后，真实 IP 位于末位。
        request = self.factory.get(
            '/api/stats/',
            REMOTE_ADDR='127.0.0.1',
            HTTP_X_FORWARDED_FOR='6.6.6.6, 10.0.0.1, 198.51.100.77',
        )

        self.assertEqual(get_client_ip(request), '198.51.100.77')

    def test_trusted_local_proxy_without_forwarded_header_falls_back(self):
        request = self.factory.get('/api/stats/', REMOTE_ADDR='127.0.0.1')

        self.assertEqual(get_client_ip(request), '127.0.0.1')


@override_settings(PUBLIC_ANTI_SCRAPE_RATE=3, PUBLIC_ANTI_SCRAPE_WINDOW=60)
class PublicAntiScrapeMiddlewareTests(SimpleTestCase):
    def setUp(self):
        cache.clear()
        self.factory = RequestFactory()
        self.middleware = PublicAntiScrapeMiddleware(lambda request: HttpResponse())

    def test_rate_limits_public_reads_per_ip(self):
        for _ in range(3):
            request = self.factory.get('/api/blog/dynamics/', REMOTE_ADDR='203.0.113.10')
            self.assertIsNone(self.middleware.process_request(request))

        blocked = self.factory.get('/api/blog/dynamics/', REMOTE_ADDR='203.0.113.10')
        response = self.middleware.process_request(blocked)

        self.assertEqual(response.status_code, 429)
        self.assertEqual(blocked.access_security_action, 'rate_limited')
        self.assertGreater(int(response['Retry-After']), 0)

        # 另一个 IP 不受影响
        other = self.factory.get('/api/blog/dynamics/', REMOTE_ADDR='203.0.113.11')
        self.assertIsNone(self.middleware.process_request(other))

    def test_blocks_known_automation_user_agents(self):
        request = self.factory.get(
            '/api/blog/dynamics/',
            REMOTE_ADDR='203.0.113.12',
            HTTP_USER_AGENT='python-requests/2.34.2',
        )

        response = self.middleware.process_request(request)

        self.assertEqual(response.status_code, 403)
        self.assertEqual(request.access_security_action, 'blocked')

    def test_allows_search_engine_crawlers(self):
        request = self.factory.get(
            '/api/blog/dynamics/',
            REMOTE_ADDR='203.0.113.13',
            HTTP_USER_AGENT='Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)',
        )

        self.assertIsNone(self.middleware.process_request(request))

    def test_exempts_whitelisted_requests(self):
        request = self.factory.get(
            '/api/blog/dynamics/',
            REMOTE_ADDR='203.0.113.14',
            HTTP_USER_AGENT='python-requests/2.34.2',
        )
        request.access_security_rule = SimpleNamespace(rule_type='whitelist')

        self.assertIsNone(self.middleware.process_request(request))

    def test_does_not_limit_non_public_endpoints(self):
        for _ in range(10):
            request = self.factory.get('/api/stats/', REMOTE_ADDR='203.0.113.15')
            self.assertIsNone(self.middleware.process_request(request))
