import time

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import override_settings
from rest_framework import status
from rest_framework.test import APITestCase

from apps.user import totp


class AuthTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.user = get_user_model().objects.create_user(
            username='editor',
            email='editor@example.com',
            password='correct-horse-battery-staple',
        )

    def _solve_captcha(self):
        response = self.client.get('/api/auth/captcha/')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.data['data']
        challenge = cache.get(f'login_captcha:{data["captcha_id"]}')
        self.assertIsNotNone(challenge)
        return {'captcha_id': data['captcha_id'], 'captcha_x': challenge['x']}

    def _login(self, username, password, captcha=None):
        if captcha is None:
            captcha = self._solve_captcha()
        payload = {'username': username, 'password': password, **captcha}
        return self.client.post('/api/auth/login/', payload)

    def _current_code(self, secret, offset=0):
        step = int(time.time()) // totp.PERIOD + offset
        return totp.code_at_step(secret, step)

    def _enable_two_factor(self):
        self.client.force_authenticate(self.user)
        setup = self.client.post('/api/auth/2fa/setup/')
        self.assertEqual(setup.status_code, status.HTTP_200_OK)
        secret = setup.data['data']['secret']
        enable = self.client.post('/api/auth/2fa/enable/', {
            'code': self._current_code(secret),
        }, format='json')
        self.assertEqual(enable.status_code, status.HTTP_200_OK)
        self.client.force_authenticate(None)
        return secret, enable.data['data']['recovery_codes']

    def test_login_returns_access_and_sets_http_only_refresh_cookie(self):
        response = self._login(self.user.username, 'correct-horse-battery-staple')

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn('access', response.data['data'])
        self.assertNotIn('refresh', response.data['data'])
        cookie = response.cookies['refresh_token']
        self.assertTrue(cookie['httponly'])
        self.assertEqual(cookie['samesite'], 'Lax')

    def test_refresh_uses_the_http_only_cookie_without_returning_a_refresh_token(self):
        login_response = self._login(self.user.username, 'correct-horse-battery-staple')

        response = self.client.post('/api/token/refresh/', {}, format='json')

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn('access', response.data['data'])
        self.assertNotIn('refresh', response.data['data'])
        self.assertNotEqual(response.data['data']['access'], login_response.data['data']['access'])

    def test_login_accepts_email_after_username_change(self):
        self.user.email = 'editor@example.com'
        self.user.save(update_fields=['email'])
        response = self._login(' EDITOR@EXAMPLE.COM ', 'correct-horse-battery-staple')
        self.assertEqual(response.status_code, 200)
        self.assertIn('access', response.data['data'])

    def test_captcha_endpoint_issues_self_contained_pngs_without_leaking_the_target(self):
        response = self.client.get('/api/auth/captcha/')

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.data['data']
        self.assertTrue(data['enabled'])
        self.assertTrue(data['bg_image'].startswith('data:image/png;base64,'))
        self.assertTrue(data['piece_image'].startswith('data:image/png;base64,'))
        self.assertEqual(data['image_width'], 320)
        self.assertNotIn('target_x', data)
        self.assertNotIn('x', data)

    def test_login_requires_a_valid_slider_captcha(self):
        response = self.client.post('/api/auth/login/', {
            'username': self.user.username,
            'password': 'correct-horse-battery-staple',
        }, format='json')
        self.assertEqual(response.status_code, 428)
        self.assertTrue(response.data['data']['captcha_invalid'])
        self.assertNotIn('refresh_token', response.cookies)

        # 滑块偏离目标位置超过容差同样不通过
        captcha = self._solve_captcha()
        captcha['captcha_x'] += 40
        response = self._login(self.user.username, 'correct-horse-battery-staple', captcha)
        self.assertEqual(response.status_code, 428)

    def test_slider_captcha_is_single_use_and_accepts_small_offset(self):
        captcha = self._solve_captcha()
        data = cache.get(f'login_captcha:{captcha["captcha_id"]}')

        # 容差内（±5px）允许通过
        captcha['captcha_x'] = data['x'] + 3
        accepted = self._login(self.user.username, 'correct-horse-battery-staple', captcha)
        self.assertEqual(accepted.status_code, 200)

        # 同一挑战不能再次使用
        reused = self._login(self.user.username, 'correct-horse-battery-staple', captcha)
        self.assertEqual(reused.status_code, 428)

        # 失败校验会作废挑战
        another = self._solve_captcha()
        another['captcha_x'] = 0
        self._login(self.user.username, 'correct-horse-battery-staple', another)
        retried = self._login(self.user.username, 'correct-horse-battery-staple', another)
        self.assertEqual(retried.status_code, 428)

    def test_user_info_requires_authentication(self):
        response = self.client.get('/api/auth/info/')

        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_user_info_accepts_login_access_token(self):
        login_response = self._login(self.user.username, 'correct-horse-battery-staple')
        access = login_response.data['data']['access']

        response = self.client.get(
            '/api/auth/info/',
            HTTP_AUTHORIZATION=f'Bearer {access}',
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data['data']['username'], self.user.username)
        self.assertNotIn('totp_secret', response.data['data'])

    def test_anonymous_registration_is_denied(self):
        response = self.client.post('/api/auth/register/', {
            'username': 'visitor',
            'email': 'visitor@example.com',
            'password': 'safe-password-123',
            'confirm_password': 'safe-password-123',
        })

        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_admin_can_create_an_account(self):
        self.user.is_staff = True
        self.user.save(update_fields=['is_staff'])
        self.client.force_authenticate(self.user)

        response = self.client.post('/api/auth/register/', {
            'username': 'writer',
            'email': 'writer@example.com',
            'password': 'safe-password-123',
            'confirm_password': 'safe-password-123',
        })

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(get_user_model().objects.filter(username='writer').exists())

    def test_authenticated_user_can_update_profile(self):
        self.client.force_authenticate(self.user)

        response = self.client.put('/api/auth/profile/', {
            'username': 'editor-renamed',
            'nickname': '编辑后的昵称',
            'email': 'updated@example.com',
            'bio': '新的个人简介',
            'avatar': 'https://example.com/avatar.png',
        }, format='json')

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.user.refresh_from_db()
        self.assertEqual(self.user.username, 'editor-renamed')
        self.assertEqual(self.user.nickname, '编辑后的昵称')
        self.assertEqual(response.data['data']['email'], 'updated@example.com')

    def test_authenticated_user_can_keep_a_relative_avatar_url_when_updating_profile(self):
        self.client.force_authenticate(self.user)
        self.user.avatar = '/media/avatars/current.png'
        self.user.save(update_fields=['avatar'])

        response = self.client.put('/api/auth/profile/', {
            'nickname': '只改昵称',
            'avatar': '/media/avatars/current.png',
        }, format='json')

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.user.refresh_from_db()
        self.assertEqual(self.user.nickname, '只改昵称')
        self.assertEqual(self.user.avatar, '/media/avatars/current.png')

    def test_authenticated_user_can_change_password(self):
        self.client.force_authenticate(self.user)

        response = self.client.put('/api/auth/password/', {
            'old_password': 'correct-horse-battery-staple',
            'new_password': 'New-safe-password-123',
        }, format='json')

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password('New-safe-password-123'))

    def test_regular_user_cannot_enumerate_user_management_resources(self):
        self.client.force_authenticate(self.user)

        response = self.client.get('/api/users/')

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_login_is_locked_after_repeated_failures_for_the_same_account(self):
        for _ in range(4):
            response = self._login(self.user.username, 'wrong-password')
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

        locked = self._login(self.user.username, 'wrong-password')
        self.assertEqual(locked.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        self.assertGreater(int(locked['Retry-After']), 0)
        self.assertTrue(locked.data['data']['locked'])

        # 锁定期内即使密码正确也不会放行
        still_locked = self._login(self.user.username, 'correct-horse-battery-staple')
        self.assertEqual(still_locked.status_code, status.HTTP_429_TOO_MANY_REQUESTS)

    @override_settings(LOGIN_IP_MAX_FAILURES=3)
    def test_login_rate_limits_spraying_across_usernames_from_one_ip(self):
        for index in range(2):
            response = self._login(f'ghost-{index}', 'wrong-password')
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

        blocked = self._login('ghost-2', 'wrong-password')
        self.assertEqual(blocked.status_code, status.HTTP_429_TOO_MANY_REQUESTS)

        victim = self._login(self.user.username, 'correct-horse-battery-staple')
        self.assertEqual(victim.status_code, status.HTTP_429_TOO_MANY_REQUESTS)

    def test_successful_login_clears_the_account_failure_counter(self):
        for _ in range(3):
            self._login(self.user.username, 'wrong-password')
        response = self._login(self.user.username, 'correct-horse-battery-staple')
        self.assertEqual(response.status_code, 200)

        # 账号计数已清零：再失败 4 次仍未到锁定阈值
        for _ in range(4):
            response = self._login(self.user.username, 'wrong-password')
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            self._login(self.user.username, 'correct-horse-battery-staple').status_code,
            status.HTTP_200_OK,
        )

    def test_two_factor_setup_enable_login_verify_and_recovery_codes(self):
        self.client.force_authenticate(self.user)
        status_response = self.client.get('/api/auth/2fa/status/')
        self.assertFalse(status_response.data['data']['enabled'])

        secret, recovery_codes = self._enable_two_factor()
        self.assertEqual(len(recovery_codes), 8)
        self.user.refresh_from_db()
        self.assertTrue(self.user.totp_enabled)
        self.client.force_authenticate(self.user)
        self.assertNotIn(secret, str(self.client.get('/api/auth/info/').data))
        self.client.force_authenticate(None)

        login = self._login(self.user.username, 'correct-horse-battery-staple')
        self.assertEqual(login.status_code, status.HTTP_200_OK)
        self.assertTrue(login.data['data']['require_2fa'])
        self.assertNotIn('access', login.data['data'])
        self.assertNotIn('refresh_token', login.cookies)
        challenge_token = login.data['data']['two_factor_token']

        code = self._current_code(secret)
        wrong = str((int(code) + 1) % 1000000).zfill(6)
        bad = self.client.post('/api/auth/2fa/verify/', {
            'token': challenge_token,
            'code': wrong,
        }, format='json')
        self.assertEqual(bad.status_code, status.HTTP_400_BAD_REQUEST)

        verified = self.client.post('/api/auth/2fa/verify/', {
            'token': challenge_token,
            'code': code,
        }, format='json')
        self.assertEqual(verified.status_code, status.HTTP_200_OK)
        self.assertIn('access', verified.data['data'])
        self.assertIn('refresh_token', verified.cookies)

        # 挑战令牌与 TOTP 码都不能重放
        reused = self.client.post('/api/auth/2fa/verify/', {
            'token': challenge_token,
            'code': code,
        }, format='json')
        self.assertEqual(reused.status_code, status.HTTP_400_BAD_REQUEST)

        second_login = self._login(self.user.username, 'correct-horse-battery-staple')
        second_token = second_login.data['data']['two_factor_token']
        replayed_code = self.client.post('/api/auth/2fa/verify/', {
            'token': second_token,
            'code': code,
        }, format='json')
        self.assertEqual(replayed_code.status_code, status.HTTP_400_BAD_REQUEST)

        # 使用恢复码登录，且恢复码只能使用一次
        recovered = self.client.post('/api/auth/2fa/verify/', {
            'token': second_token,
            'code': recovery_codes[0],
        }, format='json')
        self.assertEqual(recovered.status_code, status.HTTP_200_OK)
        self.assertIn('access', recovered.data['data'])

        third_login = self._login(self.user.username, 'correct-horse-battery-staple')
        reused_recovery = self.client.post('/api/auth/2fa/verify/', {
            'token': third_login.data['data']['two_factor_token'],
            'code': recovery_codes[0],
        }, format='json')
        self.assertEqual(reused_recovery.status_code, status.HTTP_400_BAD_REQUEST)

    def test_two_factor_enable_rejects_wrong_code(self):
        self.client.force_authenticate(self.user)
        setup = self.client.post('/api/auth/2fa/setup/')
        self.assertEqual(setup.status_code, 200)
        response = self.client.post('/api/auth/2fa/enable/', {'code': '000000'}, format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.user.refresh_from_db()
        self.assertFalse(self.user.totp_enabled)

    def test_two_factor_verify_is_invalidated_after_too_many_attempts(self):
        secret, _ = self._enable_two_factor()
        login = self._login(self.user.username, 'correct-horse-battery-staple')
        token = login.data['data']['two_factor_token']
        code = self._current_code(secret)
        wrong = str((int(code) + 1) % 1000000).zfill(6)

        with override_settings(TWO_FACTOR_MAX_ATTEMPTS=2):
            first = self.client.post('/api/auth/2fa/verify/', {
                'token': token, 'code': wrong,
            }, format='json')
            self.assertEqual(first.status_code, status.HTTP_400_BAD_REQUEST)
            second = self.client.post('/api/auth/2fa/verify/', {
                'token': token, 'code': wrong,
            }, format='json')
            self.assertEqual(second.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertTrue(second.data['data'].get('expired'))

        # 挑战已作废，之后即使输入正确验证码也不能完成登录
        after = self.client.post('/api/auth/2fa/verify/', {
            'token': token, 'code': code,
        }, format='json')
        self.assertEqual(after.status_code, status.HTTP_400_BAD_REQUEST)

    def test_two_factor_disable_requires_the_current_password(self):
        secret, _ = self._enable_two_factor()
        self.client.force_authenticate(self.user)

        wrong = self.client.post('/api/auth/2fa/disable/', {'password': 'wrong'}, format='json')
        self.assertEqual(wrong.status_code, status.HTTP_400_BAD_REQUEST)
        self.user.refresh_from_db()
        self.assertTrue(self.user.totp_enabled)

        disabled = self.client.post('/api/auth/2fa/disable/', {
            'password': 'correct-horse-battery-staple',
        }, format='json')
        self.assertEqual(disabled.status_code, status.HTTP_200_OK)
        self.user.refresh_from_db()
        self.assertFalse(self.user.totp_enabled)
        self.assertEqual(self.user.totp_secret, '')
        self.assertEqual(self.user.totp_recovery_codes, [])
