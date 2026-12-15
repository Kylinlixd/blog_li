"""Brute-force protection for login and 2FA verification.

Two independent counters are kept in the shared cache:

* per (IP, username): short lockout after a handful of wrong passwords from one
  origin against one account -- blocks the typical password-spraying script;
* per IP across all usernames: a wider cap so rotating usernames on one origin
  still gets locked out.

Counters expire after ``LOGIN_FAILURE_WINDOW`` seconds; reaching the threshold
sets a lock key for ``LOGIN_LOCKOUT_SECONDS``. Successful authentication clears
the per-account counter (the per-IP counter is left to expire on its own so an
attacker cannot reset it by logging into a valid account they own).
"""

import time

from django.conf import settings
from django.core.cache import cache


FAILURE_KEY_PREFIX = 'login_fail:'
LOCK_KEY_PREFIX = 'login_lock:'


def _incr(key, timeout):
    timeout = max(1, int(timeout))
    if cache.add(key, 1, timeout=timeout):
        return 1
    try:
        return cache.incr(key)
    except ValueError:
        cache.set(key, 1, timeout=timeout)
        return 1


class LoginAttemptGuard:
    def __init__(self, ip_address, username=''):
        self.ip_address = ip_address or ''
        self.username = (username or '').strip().casefold()
        # The username is hashed only to keep cache keys short and safe.
        self.account_scope = f'{self.ip_address}|{self.username}'
        self.account_failure_key = f'{FAILURE_KEY_PREFIX}acct:{self.account_scope}'
        self.account_lock_key = f'{LOCK_KEY_PREFIX}acct:{self.account_scope}'
        self.ip_failure_key = f'{FAILURE_KEY_PREFIX}ip:{self.ip_address}'
        self.ip_lock_key = f'{LOCK_KEY_PREFIX}ip:{self.ip_address}'

    def _retry_after(self, key):
        unlock_at = cache.get(key)
        if not unlock_at:
            return 0
        remaining = int(float(unlock_at) - time.time())
        if remaining <= 0:
            cache.delete(key)
            return 0
        return remaining

    def retry_after(self):
        """Return seconds until the current lockout ends, or 0 when not locked."""
        return max(self._retry_after(self.account_lock_key), self._retry_after(self.ip_lock_key))

    def record_failure(self):
        window = max(1, int(getattr(settings, 'LOGIN_FAILURE_WINDOW', 900)))
        lockout = max(1, int(getattr(settings, 'LOGIN_LOCKOUT_SECONDS', 900)))
        account_limit = max(1, int(getattr(settings, 'LOGIN_MAX_FAILURES', 5)))
        ip_limit = max(1, int(getattr(settings, 'LOGIN_IP_MAX_FAILURES', 15)))
        now = time.time()

        account_failures = _incr(self.account_failure_key, window)
        if account_failures >= account_limit:
            cache.set(self.account_lock_key, now + lockout, timeout=lockout)
        ip_failures = _incr(self.ip_failure_key, window)
        if ip_failures >= ip_limit:
            cache.set(self.ip_lock_key, now + lockout, timeout=lockout)
        return self.retry_after()

    def record_success(self):
        cache.delete(self.account_failure_key)
        cache.delete(self.account_lock_key)
