"""Bounded public listing requests for AMD and the Canadian bank boards."""
import logging
import time
from email.utils import parsedate_to_datetime

import requests


def temporary(error):
    if isinstance(error, requests.exceptions.SSLError):
        return False
    if isinstance(error, (requests.Timeout, requests.ConnectionError)):
        return True
    return (isinstance(error, requests.HTTPError) and error.response is not None
            and error.response.status_code in (408, 429, 500, 502, 503, 504))


def retry_after(response):
    if response is None:
        return 0
    value = response.headers.get('Retry-After')
    if not value:
        return 0
    if value.isdigit():
        return int(value)
    try:
        return max(0, parsedate_to_datetime(value).timestamp() - time.time())
    except (TypeError, ValueError, OverflowError):
        return 0


class ScanResults(list):
    partial = False
    fallback = False
    unavailable = False


class Client:
    """Serialize requests and share a retry budget across all pages of a feed."""
    def __init__(self, name, retries=2, cooldowns=None):
        self.name = name
        self.retries = retries
        self.cooldowns = cooldowns if cooldowns is not None else {}
        self.count = 0
        self.next_request = 0

    def read(self, request, url, **kwargs):
        if self.cooldowns.get(self.name, 0) > time.time():
            raise requests.Timeout(f'{self.name} deferred until rate-limit cooldown ends')
        for attempt in range(self.retries + 1):
            delay = self.next_request - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            self.count += 1
            self.next_request = time.monotonic() + 0.65
            try:
                response = request(url, timeout=(5, 20), **kwargs)
                response.raise_for_status()
                self.cooldowns.pop(self.name, None)
                return response
            except requests.RequestException as error:
                if not temporary(error):
                    raise
                wait = retry_after(error.response)
                limited = error.response is not None and error.response.status_code == 429
                if not self.retries or wait > 20 or (limited and not wait):
                    if limited or wait or isinstance(error, requests.Timeout):
                        self.cooldowns[self.name] = time.time() + max(wait, 300)
                    raise
                self.retries -= 1
                wait = max(wait, (5 if limited else 2) * 2 ** attempt)
                logging.warning('%s: %s, retrying in %.1fs', self.name,
                                error.response.status_code if error.response is not None
                                else type(error).__name__, wait)
                time.sleep(wait)
