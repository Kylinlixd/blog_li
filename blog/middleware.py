from django.http import JsonResponse
from django.utils.deprecation import MiddlewareMixin
from rest_framework import status
from django.urls import resolve
from django.core.exceptions import PermissionDenied, ObjectDoesNotExist
from django.db import IntegrityError
from django.conf import settings
import logging
import re
import traceback
import time
from rest_framework_simplejwt.exceptions import InvalidToken, TokenError
import uuid
from django.core.cache import cache
from django.utils import timezone
from django.db import close_old_connections
from blog.request_utils import get_client_ip

logger = logging.getLogger(__name__)

# 常见脚本/无头浏览器 UA 特征。搜索引擎爬虫 UA 先放行，避免误伤 SEO。
AUTOMATION_UA_PATTERN = re.compile(
    r'(python-requests|python-urllib|aiohttp|httpx|scrapy|curl/|wget/|'
    r'go-http-client|java/|apache-httpclient|libwww-perl|headlesschrome|'
    r'phantomjs|selenium|puppeteer|playwright|webdriver)',
    re.IGNORECASE,
)
SEARCH_ENGINE_UA_PATTERN = re.compile(
    r'(googlebot|bingbot|baiduspider|sogou|360spider|yandexbot|duckduckbot|'
    r'applebot|slurp|twitterbot|facebookexternalhit|bytespider)',
    re.IGNORECASE,
)


class IpSecurityMiddleware(MiddlewareMixin):
    """Enforce manual whitelist, ban/blacklist and rate-limit rules for API calls."""

    def process_request(self, request):
        if request.method == 'OPTIONS' or not request.path.startswith('/api/'):
            return None

        ip_address = get_client_ip(request)
        if not ip_address:
            return None

        from apps.access_log.models import IpSecurityRule
        from apps.access_log.rules import increment_rate_bucket, precedence_for_ip

        rule = precedence_for_ip(ip_address)
        if rule is None:
            return None

        if rule.rule_type == 'whitelist':
            request.access_security_rule = rule
            return None
        if rule.rule_type in {'ban', 'blacklist'}:
            request.access_security_rule = rule
            request.access_security_action = 'blocked'
            return JsonResponse({
                'code': 403,
                'message': '该 IP 已被限制访问',
                'data': {'rule_type': rule.rule_type},
            }, status=403)
        if rule.rule_type == 'rate_limit':
            count = increment_rate_bucket(rule, ip_address)
            if count > (rule.requests or 0):
                request.access_security_rule = rule
                request.access_security_action = 'rate_limited'
                response = JsonResponse({
                    'code': 429,
                    'message': '请求过于频繁，请稍后重试',
                    'data': {'retry_after': rule.window_seconds},
                }, status=429)
                response['Retry-After'] = str(rule.window_seconds or 60)
                return response
        return None


class PublicAntiScrapeMiddleware(MiddlewareMixin):
    """Throttle and reject automated scraping of public blog APIs.

    * Known scripting/headless user agents are rejected outright on /api/blog/.
    * Anonymous reads are additionally capped per IP in a fixed window across
      all public endpoints, so distributing requests across list/detail/search
      endpoints cannot bypass per-endpoint DRF throttles.
    """

    def process_request(self, request):
        if not getattr(settings, 'PUBLIC_ANTI_SCRAPE_ENABLED', True):
            return None
        if request.method == 'OPTIONS' or not request.path.startswith('/api/blog/'):
            return None

        rule = getattr(request, 'access_security_rule', None)
        if rule is not None and getattr(rule, 'rule_type', '') == 'whitelist':
            return None

        user_agent = request.META.get('HTTP_USER_AGENT', '') or ''
        if (
            user_agent
            and not SEARCH_ENGINE_UA_PATTERN.search(user_agent)
            and AUTOMATION_UA_PATTERN.search(user_agent)
        ):
            request.access_security_action = 'blocked'
            return JsonResponse({
                'code': 403,
                'message': '禁止自动化抓取公开内容',
                'data': None,
            }, status=403)

        if request.method not in ('GET', 'HEAD'):
            return None

        ip_address = get_client_ip(request)
        if not ip_address:
            return None

        window = max(1, int(getattr(settings, 'PUBLIC_ANTI_SCRAPE_WINDOW', 60)))
        limit = max(1, int(getattr(settings, 'PUBLIC_ANTI_SCRAPE_RATE', 90)))
        now = int(time.time())
        bucket = now // window
        elapsed = now % window
        retry_after = max(1, window - elapsed)
        key = f'public_antiscrape:{ip_address}:{bucket}'
        timeout = window * 2
        if cache.add(key, 1, timeout=timeout):
            count = 1
        else:
            try:
                count = cache.incr(key)
            except ValueError:
                cache.set(key, 1, timeout=timeout)
                count = 1
        if count > limit:
            request.access_security_action = 'rate_limited'
            response = JsonResponse({
                'code': 429,
                'message': '访问过于频繁，请稍后再试',
                'data': {'retry_after': retry_after},
            }, status=429)
            response['Retry-After'] = str(retry_after)
            return response
        return None


class AccessLogMiddleware(MiddlewareMixin):
    """Persist API access metadata without logging static files or the log endpoint itself."""
    def process_response(self, request, response):
        if (
            request.path.startswith('/api/')
            and not request.path.startswith('/api/access-logs/')
            and request.path != '/api/system/health/'
        ):
            try:
                from apps.access_log.device import parse_user_agent
                from apps.access_log.log_writer import enqueue_access_log
                from apps.access_log.models import AccessLog
                ip = get_client_ip(request)
                user_agent = request.META.get('HTTP_USER_AGENT', '')[:500]
                device_type, device_model = parse_user_agent(user_agent)
                fields = dict(
                    ip_address=ip,
                    method=request.method,
                    path=request.path[:255],
                    status_code=response.status_code,
                    user_agent=user_agent,
                    device_type=device_type,
                    device_model=device_model,
                    user=request.user if getattr(request.user, 'is_authenticated', False) else None,
                    security_rule=getattr(request, 'access_security_rule', None),
                    security_action=getattr(request, 'access_security_action', ''),
                )
                if getattr(settings, 'ACCESS_LOG_SYNC', False):
                    AccessLog.objects.create(**fields)
                else:
                    # 默认走内存队列异步批量落库，响应路径不再阻塞写库
                    enqueue_access_log(fields)
            except Exception:
                close_old_connections()
        return response


class APIExceptionMiddleware(MiddlewareMixin):
    """
    全局异常处理中间件
    """
    def process_exception(self, request, exception):
        """
        处理视图函数抛出的异常
        """
        # 只处理API请求
        if not request.path.startswith('/api') and not request.path.startswith('/blog'):
            return None
            
        # 获取异常的详细信息
        error_class = exception.__class__.__name__
        error_detail = str(exception)
        error_traceback = traceback.format_exc()
        
        # 处理JWT令牌相关异常
        if isinstance(exception, (InvalidToken, TokenError)):
            error_message = '身份验证失败，请重新登录'
            
            # 提供更具体的错误信息
            if 'bad_authorization_header' in str(exception):
                error_message = '认证格式错误，请确保使用"Bearer access_token"格式'
            elif 'token_not_valid' in str(exception):
                error_message = '令牌无效或已过期，请使用有效的访问令牌(access_token)'
                
            response_data = {
                'code': status.HTTP_401_UNAUTHORIZED,
                'message': error_message,
                'data': None
            }
            
            # 在DEBUG模式下，添加详细的错误信息
            if settings.DEBUG:
                response_data['debug'] = {
                    'exception_class': error_class,
                    'exception_detail': error_detail,
                    'traceback': error_traceback.split('\n')
                }
                
            return JsonResponse(response_data, status=status.HTTP_401_UNAUTHORIZED)
            
        # 根据异常类型返回不同的错误信息
        elif isinstance(exception, ObjectDoesNotExist):
            response_data = {
                'code': status.HTTP_404_NOT_FOUND,
                'message': '请求的资源不存在',
                'data': None
            }
            
        elif isinstance(exception, PermissionDenied):
            response_data = {
                'code': status.HTTP_403_FORBIDDEN,
                'message': '没有权限执行此操作',
                'data': None
            }
            
        elif isinstance(exception, IntegrityError):
            logger.warning('数据完整性错误 %s %s: %s', request.method, request.path, exception)
            response_data = {
                'code': status.HTTP_400_BAD_REQUEST,
                'message': '数据完整性错误，可能存在重复数据',
                'data': None
            }
            
        else:
            # 其他未处理的异常：必须落日志，否则 500 在生产环境完全无痕
            logger.error(
                '未处理异常 %s %s requestId=%s: %s',
                request.method,
                request.path,
                getattr(request, 'request_id', None),
                exception,
                exc_info=exception,
            )
            response_data = {
                'code': status.HTTP_500_INTERNAL_SERVER_ERROR,
                'message': '服务器内部错误',
                'data': None
            }
            
        # 在DEBUG模式下，添加详细的错误信息
        if settings.DEBUG:
            response_data['debug'] = {
                'exception_class': error_class,
                'exception_detail': error_detail,
                'traceback': error_traceback.split('\n')
            }
            
        if isinstance(exception, ObjectDoesNotExist):
            return JsonResponse(response_data, status=status.HTTP_404_NOT_FOUND)
        elif isinstance(exception, PermissionDenied):
            return JsonResponse(response_data, status=status.HTTP_403_FORBIDDEN)
        elif isinstance(exception, IntegrityError):
            return JsonResponse(response_data, status=status.HTTP_400_BAD_REQUEST)
        else:
            return JsonResponse(response_data, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
            
    def process_response(self, request, response):
        """
        处理404错误
        """
        # 只处理API请求的404
        content_type = response.get('Content-Type', '').split(';', 1)[0].strip().lower()
        if (
            response.status_code == 404
            and content_type != 'application/json'
            and (request.path.startswith('/api') or request.path.startswith('/blog'))
        ):
            response_data = {
                'code': status.HTTP_404_NOT_FOUND,
                'message': '请求的接口不存在',
                'data': None
            }
            
            # 在DEBUG模式下，添加更多信息
            if settings.DEBUG:
                response_data['debug'] = {
                    'path': request.path,
                    'method': request.method,
                    'GET': dict(request.GET),
                    'POST': dict(request.POST) if request.method == 'POST' else None
                }
                
            return JsonResponse(response_data, status=status.HTTP_404_NOT_FOUND)
            
        return response 

class RequestIdMiddleware(MiddlewareMixin):
    """Attach a request ID and reject duplicate mutation requests for five minutes."""

    def process_request(self, request):
        request_id = request.headers.get('X-Request-ID') or str(uuid.uuid4())
        request.request_id = request_id
        request.META['HTTP_X_REQUEST_ID'] = request_id

        if request.method not in {'POST', 'PUT', 'PATCH', 'DELETE'}:
            return None

        cache_key = f'request_id:{request_id}'
        if not cache.add(cache_key, True, 300):
            first_request_time = cache.get(f'{cache_key}:time')
            return JsonResponse({
                'code': status.HTTP_409_CONFLICT,
                'message': '请求重复提交',
                'data': {
                    'request_id': request_id,
                    'first_request_time': first_request_time
                }
            }, status=status.HTTP_409_CONFLICT)

        cache.set(f'{cache_key}:time', timezone.now().isoformat(), 300)
        return None

    def process_response(self, request, response):
        request_id = getattr(request, 'request_id', None)
        if request_id:
            response['X-Request-ID'] = request_id
            if response.status_code >= 500:
                # 5xx 意味着业务没有执行成功：释放幂等标记，
                # 客户端用同一 X-Request-ID 重试不会被 409 挡住
                cache.delete(f'request_id:{request_id}')
                cache.delete(f'request_id:{request_id}:time')
        return response
