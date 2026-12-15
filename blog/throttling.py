"""Shared DRF throttles for public-facing endpoints.

``ScopedRateThrottle`` can only apply one rate per view because the scope lives
on the view. These fixed-scope throttles let a view compose several windows
(e.g. a short burst cap plus an hourly cap) while still keying on the client IP
resolved through the trusted proxy configuration.
"""

from rest_framework.throttling import SimpleRateThrottle


class IPRateThrottle(SimpleRateThrottle):
    """Rate limit anonymous/public endpoints by client IP only."""

    def get_cache_key(self, request, view):
        if not self.scope:
            return None
        return self.cache_format % {
            'scope': self.scope,
            'ident': self.get_ident(request),
        }


class CaptchaThrottle(IPRateThrottle):
    scope = 'captcha'


class LoginTwoFactorThrottle(IPRateThrottle):
    scope = 'login_2fa'


class CommentMinuteThrottle(IPRateThrottle):
    scope = 'public_comment_minute'


class CommentHourThrottle(IPRateThrottle):
    scope = 'public_comment_hour'


class CommentListThrottle(IPRateThrottle):
    scope = 'public_comment_list'
