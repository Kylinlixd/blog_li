from rest_framework import viewsets, status
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated, AllowAny
from rest_framework.throttling import ScopedRateThrottle
from blog.pagination import StandardPagination
from rest_framework.views import APIView
from rest_framework.exceptions import AuthenticationFailed
from rest_framework_simplejwt.views import TokenObtainPairView
from django.contrib.auth import get_user_model, authenticate
from django.contrib.auth.password_validation import validate_password
from .serializers import (
    UserSerializer, UserLoginSerializer, UserRegisterSerializer,
    UserProfileSerializer, ChangePasswordSerializer, CustomTokenObtainPairSerializer,
    TwoFactorVerifySerializer, TwoFactorEnableSerializer, TwoFactorDisableSerializer,
)
from datetime import datetime, timedelta, timezone
from django.conf import settings
from django.core.cache import cache
from .models import TokenBlacklist
from rest_framework_simplejwt.tokens import RefreshToken, TokenError
from django.utils.translation import gettext_lazy as _
from .authentication import CustomJWTAuthentication
from .permissions import IsUserAdmin
from .captcha import create_challenge, verify_challenge
from .security import LoginAttemptGuard
from . import totp
from blog.request_utils import get_client_ip
from blog.throttling import CaptchaThrottle, LoginTwoFactorThrottle
import jwt
import logging
import secrets

User = get_user_model()
logger = logging.getLogger(__name__)

TWO_FACTOR_CHALLENGE_PREFIX = 'two_factor_challenge:'
TWO_FACTOR_ATTEMPTS_PREFIX = 'two_factor_attempts:'


def _locked_response(retry_after):
    retry_after = max(1, int(retry_after))
    response = Response({
        'code': 429,
        'message': '登录失败次数过多，请稍后再试',
        'data': {'locked': True, 'retry_after': retry_after},
    }, status=status.HTTP_429_TOO_MANY_REQUESTS)
    response['Retry-After'] = str(retry_after)
    return response


def _bump_counter(key, timeout):
    timeout = max(1, int(timeout))
    if cache.add(key, 1, timeout=timeout):
        return 1
    try:
        return cache.incr(key)
    except ValueError:
        cache.set(key, 1, timeout=timeout)
        return 1


class SliderCaptchaView(APIView):
    """Issue a one-time slider CAPTCHA challenge for the login form."""

    permission_classes = [AllowAny]
    authentication_classes = []

    def get_throttles(self):
        return [CaptchaThrottle()]

    def get(self, request):
        if not settings.LOGIN_CAPTCHA_ENABLED:
            return Response({
                'code': 200,
                'message': 'success',
                'data': {'enabled': False},
            })
        data = create_challenge()
        data['enabled'] = True
        return Response({'code': 200, 'message': 'success', 'data': data})


class TwoFactorVerifyView(APIView):
    """Complete a login that requires a TOTP or recovery code."""

    permission_classes = [AllowAny]
    authentication_classes = []

    def get_throttles(self):
        return [LoginTwoFactorThrottle()]

    def post(self, request):
        if not settings.TWO_FACTOR_ENABLED:
            return Response({
                'code': 400,
                'message': '两步验证未启用',
                'data': None,
            }, status=status.HTTP_400_BAD_REQUEST)
        serializer = TwoFactorVerifySerializer(data=request.data)
        if not serializer.is_valid():
            return Response({
                'code': 400,
                'message': '请求参数有误',
                'data': None,
            }, status=status.HTTP_400_BAD_REQUEST)

        token = serializer.validated_data['token']
        code = serializer.validated_data['code'].strip()
        challenge_key = TWO_FACTOR_CHALLENGE_PREFIX + token
        challenge = cache.get(challenge_key)
        if not challenge:
            return Response({
                'code': 400,
                'message': '验证已过期，请返回重新登录',
                'data': {'expired': True},
            }, status=status.HTTP_400_BAD_REQUEST)

        ip_address = get_client_ip(request) or ''
        if challenge.get('ip') and challenge['ip'] != ip_address:
            cache.delete(challenge_key)
            return Response({
                'code': 400,
                'message': '验证已过期，请返回重新登录',
                'data': {'expired': True},
            }, status=status.HTTP_400_BAD_REQUEST)

        try:
            user = User.objects.get(pk=challenge['user_id'], is_active=True)
        except User.DoesNotExist:
            cache.delete(challenge_key)
            return Response({
                'code': 400,
                'message': '验证已过期，请返回重新登录',
                'data': {'expired': True},
            }, status=status.HTTP_400_BAD_REQUEST)

        guard = LoginAttemptGuard(challenge.get('ip') or ip_address, user.username)
        retry_after = guard.retry_after()
        if retry_after:
            return _locked_response(retry_after)

        valid = False
        if user.totp_secret:
            step = totp.verify_code(user.totp_secret, code)
            if step is not None and totp.consume_step(user.pk, step):
                valid = True
        if not valid:
            valid = totp.verify_recovery_code(user, code)

        if not valid:
            attempts_key = TWO_FACTOR_ATTEMPTS_PREFIX + token
            attempts = _bump_counter(attempts_key, settings.TWO_FACTOR_CHALLENGE_TTL)
            retry_after = guard.record_failure()
            if attempts >= max(1, int(settings.TWO_FACTOR_MAX_ATTEMPTS)):
                cache.delete(challenge_key)
                cache.delete(attempts_key)
                if retry_after:
                    return _locked_response(retry_after)
                return Response({
                    'code': 400,
                    'message': '验证失败次数过多，请返回重新登录',
                    'data': {'expired': True},
                }, status=status.HTTP_400_BAD_REQUEST)
            if retry_after:
                return _locked_response(retry_after)
            return Response({
                'code': 400,
                'message': '验证码错误或已过期',
                'data': {'two_factor_invalid': True},
            }, status=status.HTTP_400_BAD_REQUEST)

        cache.delete(challenge_key)
        cache.delete(TWO_FACTOR_ATTEMPTS_PREFIX + token)
        guard.record_success()
        return UserViewSet._token_response(user)


class UserViewSet(viewsets.ModelViewSet):
    queryset = User.objects.all()
    serializer_class = UserSerializer
    pagination_class = StandardPagination
    permission_classes = [IsAuthenticated]
    authentication_classes = [CustomJWTAuthentication]

    @staticmethod
    def _serializer_message(errors):
        return '；'.join(
            f'{field}: {"、".join(str(item) for item in messages)}'
            for field, messages in errors.items()
        )
    
    def get_permissions(self):
        if self.action == 'login':
            return [AllowAny()]
        if self.action == 'register':
            return [IsUserAdmin()]
        if self.action in {'list', 'retrieve', 'create', 'update', 'partial_update', 'destroy'}:
            return [IsUserAdmin()]
        return super().get_permissions()

    def get_throttles(self):
        if self.action == 'login':
            self.throttle_scope = 'login'
            return [ScopedRateThrottle()]
        return []

    @staticmethod
    def _token_response(user, message='登录成功'):
        refresh = RefreshToken.for_user(user)
        response = Response({
            'code': 200,
            'data': {'access': str(refresh.access_token)},
            'message': message,
        })
        UserViewSet._set_refresh_cookie(response, str(refresh))
        return response

    @staticmethod
    def _set_refresh_cookie(response, refresh_token):
        response.set_cookie(
            'refresh_token',
            refresh_token,
            httponly=True,
            secure=not settings.DEBUG,
            samesite='Lax',
            path='/',
            max_age=int(settings.SIMPLE_JWT['REFRESH_TOKEN_LIFETIME'].total_seconds()),
        )
    
    @action(detail=False, methods=['post'])
    def login(self, request):
        serializer = UserLoginSerializer(data=request.data)
        if serializer.is_valid():
            username = serializer.validated_data['username'].strip()
            password = serializer.validated_data['password']

            # 1. 先校验滑动图形验证码：失败时不消耗密码尝试次数，也不泄露账号是否存在。
            if settings.LOGIN_CAPTCHA_ENABLED:
                captcha_x = serializer.validated_data.get('captcha_x')
                if captcha_x is None or not verify_challenge(
                    serializer.validated_data.get('captcha_id'), captcha_x
                ):
                    return Response({
                        'code': 428,
                        'message': '滑动验证未通过，请重新拖动滑块',
                        'data': {'captcha_invalid': True},
                    }, status=428)

            ip_address = get_client_ip(request) or ''
            guard = LoginAttemptGuard(ip_address, username)
            retry_after = guard.retry_after()
            if retry_after:
                return _locked_response(retry_after)

            user = authenticate(username=username, password=password)
            # 修改用户名后，允许使用当前邮箱或昵称登录，避免旧用户名缓存导致账号无法找回。
            if user is None:
                candidate = User.objects.filter(email__iexact=username).first()
                if candidate is None:
                    candidate = User.objects.filter(nickname=username).first()
                if (
                    candidate is not None
                    and candidate.is_active
                    and candidate.check_password(password)
                ):
                    user = candidate
            if user:
                # 已开启两步验证：先发短期挑战令牌，验证通过后才签发正式令牌。
                if settings.TWO_FACTOR_ENABLED and user.totp_enabled:
                    token = secrets.token_urlsafe(32)
                    cache.set(
                        TWO_FACTOR_CHALLENGE_PREFIX + token,
                        {
                            'user_id': user.pk,
                            'username': user.username,
                            'ip': ip_address,
                        },
                        timeout=max(30, int(settings.TWO_FACTOR_CHALLENGE_TTL)),
                    )
                    return Response({
                        'code': 200,
                        'message': '需要两步验证',
                        'data': {
                            'require_2fa': True,
                            'two_factor_token': token,
                            'expires_in': max(30, int(settings.TWO_FACTOR_CHALLENGE_TTL)),
                        },
                    })
                guard.record_success()
                return self._token_response(user)
            else:
                retry_after = guard.record_failure()
                if retry_after:
                    return _locked_response(retry_after)
                return Response({
                    'code': 400,
                    'message': '用户名或密码错误'
                }, status=status.HTTP_400_BAD_REQUEST)
        else:
            # errors 是 {field: [msg, ...]} 字典；message 契约要求是字符串
            flat_errors = []
            for field, messages in serializer.errors.items():
                if isinstance(messages, dict):
                    for sub_messages in messages.values():
                        flat_errors.extend(f'{field}: {item}' for item in sub_messages)
                else:
                    flat_errors.extend(f'{field}: {item}' for item in messages)
            detail = '；'.join(flat_errors) if flat_errors else '请求参数有误'
            return Response({
                'code': 400,
                'message': detail,
                'data': None
            }, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=False, methods=['post'], url_path='2fa/setup')
    def two_factor_setup(self, request):
        if not settings.TWO_FACTOR_ENABLED:
            return Response({'code': 400, 'message': '两步验证未启用'}, status=400)
        user = request.user
        if user.totp_enabled:
            return Response({'code': 400, 'message': '两步验证已启用'}, status=400)
        secret = totp.generate_secret()
        user.totp_secret = secret
        user.totp_enabled = False
        user.totp_recovery_codes = []
        user.save(update_fields=['totp_secret', 'totp_enabled', 'totp_recovery_codes', 'updated_at'])
        return Response({
            'code': 200,
            'message': 'success',
            'data': {
                'secret': secret,
                'otpauth_url': totp.build_otpauth_url(secret, user.username),
                'issuer': settings.TWO_FACTOR_ISSUER,
                'account': user.username,
                'digits': totp.DIGITS,
                'period': totp.PERIOD,
            },
        })

    @action(detail=False, methods=['post'], url_path='2fa/enable')
    def two_factor_enable(self, request):
        if not settings.TWO_FACTOR_ENABLED:
            return Response({'code': 400, 'message': '两步验证未启用'}, status=400)
        serializer = TwoFactorEnableSerializer(data=request.data)
        if not serializer.is_valid():
            return Response({'code': 400, 'message': '请输入 6 位验证码'}, status=400)
        user = request.user
        if user.totp_enabled:
            return Response({'code': 400, 'message': '两步验证已启用'}, status=400)
        if not user.totp_secret:
            return Response({'code': 400, 'message': '请先生成两步验证密钥'}, status=400)
        if totp.verify_code(user.totp_secret, serializer.validated_data['code']) is None:
            return Response({'code': 400, 'message': '验证码不正确'}, status=400)
        recovery_codes = totp.generate_recovery_codes()
        user.totp_enabled = True
        user.totp_recovery_codes = totp.hash_recovery_codes(recovery_codes)
        user.save(update_fields=['totp_enabled', 'totp_recovery_codes', 'updated_at'])
        return Response({
            'code': 200,
            'message': '两步验证已启用',
            'data': {'enabled': True, 'recovery_codes': recovery_codes},
        })

    @action(detail=False, methods=['post'], url_path='2fa/disable')
    def two_factor_disable(self, request):
        serializer = TwoFactorDisableSerializer(data=request.data)
        if not serializer.is_valid():
            return Response({'code': 400, 'message': '请输入当前密码'}, status=400)
        user = request.user
        if not user.totp_enabled:
            return Response({'code': 400, 'message': '两步验证未启用'}, status=400)
        if not user.check_password(serializer.validated_data['password']):
            return Response({'code': 400, 'message': '密码错误'}, status=400)
        user.totp_secret = ''
        user.totp_enabled = False
        user.totp_recovery_codes = []
        user.save(update_fields=['totp_secret', 'totp_enabled', 'totp_recovery_codes', 'updated_at'])
        return Response({'code': 200, 'message': '两步验证已关闭', 'data': {'enabled': False}})

    @action(detail=False, methods=['get'], url_path='2fa/status')
    def two_factor_status(self, request):
        return Response({
            'code': 200,
            'message': 'success',
            'data': {
                'enabled': bool(request.user.totp_enabled),
                'available': bool(settings.TWO_FACTOR_ENABLED),
            },
        })
    
    @action(detail=False, methods=['post'])
    def register(self, request):
        serializer = UserRegisterSerializer(data=request.data)
        if serializer.is_valid():
            user = serializer.save()
            refresh = RefreshToken.for_user(user)
            access_token = str(refresh.access_token)
            refresh_token = str(refresh)

            response = Response({
                'code': 200,
                'data': {
                    'access': access_token
                },
                'message': '注册成功'
            })
            self._set_refresh_cookie(response, refresh_token)
            return response
        else:
            # errors 是 {field: [msg, ...]} 字典；message 契约要求是字符串
            flat_errors = []
            for field, messages in serializer.errors.items():
                if isinstance(messages, dict):
                    for sub_messages in messages.values():
                        flat_errors.extend(f'{field}: {item}' for item in sub_messages)
                else:
                    flat_errors.extend(f'{field}: {item}' for item in messages)
            detail = '；'.join(flat_errors) if flat_errors else '请求参数有误'
            return Response({
                'code': 400,
                'message': detail,
                'data': None
            }, status=status.HTTP_400_BAD_REQUEST)
    
    @action(detail=False, methods=['post'])
    def logout(self, request):
        try:
            # 获取当前访问令牌
            auth_header = request.META.get('HTTP_AUTHORIZATION', '')
            if auth_header.startswith('Bearer '):
                token = auth_header.split(' ')[1]
                TokenBlacklist.add_token_to_blacklist(token)

            refresh_token = request.COOKIES.get('refresh_token')
            if refresh_token and not TokenBlacklist.is_blacklisted(refresh_token):
                try:
                    refresh = RefreshToken(refresh_token)
                    exp = refresh.get('exp')
                    expires_delta = max(
                        timedelta(seconds=1),
                        datetime.fromtimestamp(exp, tz=timezone.utc) - datetime.now(timezone.utc),
                    )
                    TokenBlacklist.add_token_to_blacklist(refresh_token, expires_delta)
                except (TokenError, ValueError, TypeError):
                    pass
            
            # 清除刷新令牌 cookie
            response = Response({
                'code': 200,
                'message': '退出登录成功',
                'data': None
            })
            response.delete_cookie('refresh_token', path='/')
            return response
            
        except Exception as e:
            logger.warning('Logout failed: %s', e)
            return Response({
                'code': 400,
                'message': '退出登录失败，请稍后重试'
            }, status=status.HTTP_400_BAD_REQUEST)
    
    @action(detail=False, methods=['get'])
    def info(self, request):
        serializer = self.get_serializer(request.user)
        return Response({
            'code': 200,
            'data': serializer.data,
            'message': 'success'
        })
    
    @action(detail=False, methods=['put'])
    def password(self, request):
        user = request.user
        serializer = ChangePasswordSerializer(data=request.data)
        if not serializer.is_valid():
            return Response({'code': 400, 'message': self._serializer_message(serializer.errors)}, status=status.HTTP_400_BAD_REQUEST)

        old_password = serializer.validated_data['old_password']
        new_password = serializer.validated_data['new_password']
        if not user.check_password(old_password):
            return Response({
                'code': 400,
                'message': '原密码错误'
            }, status=status.HTTP_400_BAD_REQUEST)

        try:
            validate_password(new_password, user)
        except Exception as exc:
            return Response({
                'code': 400,
                'message': exc.messages if hasattr(exc, 'messages') else str(exc)
            }, status=status.HTTP_400_BAD_REQUEST)
        
        user.set_password(new_password)
        user.save(update_fields=['password', 'updated_at'] if hasattr(user, 'updated_at') else ['password'])
        
        return Response({
            'code': 200,
            'message': '密码修改成功'
        })
    
    @action(detail=False, methods=['put'])
    def profile(self, request):
        user = request.user
        serializer = UserProfileSerializer(user, data=request.data, partial=True)
        if serializer.is_valid():
            serializer.save()
            user.refresh_from_db()
            return Response({
                'code': 200,
                'data': {
                    **UserSerializer(user).data,
                    'created_at': user.date_joined,
                    'updated_at': user.last_login
                },
                'message': '个人信息更新成功'
            })
        else:
            return Response({
                'code': 400,
                'message': self._serializer_message(serializer.errors)
            }, status=status.HTTP_400_BAD_REQUEST)

class CustomTokenObtainPairView(TokenObtainPairView):
    serializer_class = CustomTokenObtainPairSerializer


class CookieTokenRefreshView(APIView):
    """使用 HttpOnly Cookie 轮换 refresh token，不把长期令牌返回给前端脚本。"""

    permission_classes = [AllowAny]

    def post(self, request):
        raw_token = request.COOKIES.get('refresh_token')
        if not raw_token or TokenBlacklist.is_blacklisted(raw_token):
            return Response({'code': 401, 'message': '刷新令牌无效或已过期'}, status=401)

        try:
            refresh = RefreshToken(raw_token)
            user_id = refresh.get('user_id')
            user = User.objects.get(pk=user_id, is_active=True)
            exp = refresh.get('exp')
            expires_delta = max(
                timedelta(seconds=1),
                datetime.fromtimestamp(exp, tz=timezone.utc) - datetime.now(timezone.utc),
            )
            TokenBlacklist.add_token_to_blacklist(raw_token, expires_delta)
            next_refresh = RefreshToken.for_user(user)
            response = Response({
                'code': 200,
                'data': {'access': str(next_refresh.access_token)},
                'message': '令牌刷新成功',
            })
            UserViewSet._set_refresh_cookie(response, str(next_refresh))
            return response
        except (TokenError, User.DoesNotExist, ValueError, TypeError):
            return Response({'code': 401, 'message': '刷新令牌无效或已过期'}, status=401)
