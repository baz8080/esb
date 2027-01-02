"""HTTP client for the ESB PowerCheck API.

Stdlib only, deliberately: this job has to keep running unattended for years and
every dependency is a future breakage. The error taxonomy here drives the process
exit code and the alert that gets pushed, so the distinctions it draws are the
ones a human will be woken by.
"""

from __future__ import annotations

import gzip
import http.client
import json
import os
import random
import time
import urllib.error
import urllib.request
import zlib

BASE_URL = "https://api.esb.ie/esbn/powercheck/v1.0"

# The key is de-facto public: it ships in the JavaScript of the PowerCheck site
# and is visible in any browser's network tab. It is embedded here so the tool
# works out of the box, and so that the alerting path fires loudly if ESB ever
# rotates it. Override with ESB_API_KEY.
DEFAULT_API_KEY = "f713e48af3a746bbb1b110ab69113960"

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/26.5.2 Safari/605.1.15"
)

DEFAULT_TIMEOUT = 15.0
DEFAULT_RETRIES = 3
ERROR_BODY_CHARS = 200
# The longest Retry-After a call waits for. Two this long still end before systemd's backstop.
MAX_RETRY_AFTER_S = 20


class EsbError(Exception):
    """Base for all API errors."""


class AuthError(EsbError):
    """HTTP 401 or 403 - the subscription key was rejected or missing.

    Never retried: a rejected key will not start working on the next attempt.
    """

    def __init__(self, message: str, http_status: int = 401):
        super().__init__(message)
        self.http_status = http_status


class NotFound(EsbError):
    """HTTP 404 - outage ID unknown.

    Routine, not exceptional: an outage can be purged in the seconds between the
    list call and its detail call.
    """


class TransientError(EsbError):
    """Network failure, timeout, 429 or 5xx. Retried with backoff."""


class RateLimited(TransientError):
    """HTTP 429. `retry_after_s` is the wait the server asked for, where it named one in seconds."""

    def __init__(self, message: str, retry_after_s: float | None = None):
        super().__init__(message)
        self.retry_after_s = retry_after_s


class ApiError(EsbError):
    """Any other unexpected HTTP status."""


def _decode(raw: bytes, headers) -> str:
    """Decode a response body.

    The API gzips every response and ignores Accept-Encoding entirely (identity,
    gzip, and omitting the header all come back gzipped), so this checks the
    actual Content-Encoding rather than trusting what we asked for.
    """
    encoding = (headers.get("Content-Encoding") or "").lower()
    if "gzip" in encoding:
        raw = gzip.decompress(raw)
    return raw.decode("utf-8")


def _retry_after_seconds(headers) -> float | None:
    """Retry-After in seconds. A date is ignored, and the backoff applies."""
    value = ((headers or {}).get("Retry-After") or "").strip()
    return float(value) if value.isdecimal() else None


def _seconds_before_retry(error: TransientError, attempt: int) -> float | None:
    """How long to wait before the next attempt, or None when the server asked for too long."""
    # Jitter so a NAS rebooting mid-incident doesn't sync up with
    # any other client retrying against the same endpoint.
    backoff = 2**attempt + random.random()
    asked = error.retry_after_s if isinstance(error, RateLimited) else None
    if asked is None:
        return backoff
    if asked > MAX_RETRY_AFTER_S:
        return None
    return max(backoff, asked)


class EsbClient:
    def __init__(
        self,
        api_key: str | None = None,
        base_url: str = BASE_URL,
        timeout: float = DEFAULT_TIMEOUT,
        retries: int = DEFAULT_RETRIES,
        sleep=time.sleep,
    ):
        self.api_key = api_key or os.environ.get("ESB_API_KEY") or DEFAULT_API_KEY
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.retries = retries
        self._sleep = sleep

    @property
    def masked_key(self) -> str:
        key = self.api_key
        if len(key) <= 10:
            return "***"
        return f"{key[:6]}...{key[-4:]}"

    def _request(self, url: str) -> str:
        req = urllib.request.Request(
            url,
            headers={
                "Accept": "application/json, text/javascript, */*; q=0.01",
                "User-Agent": USER_AGENT,
                "API-Subscription-Key": self.api_key,
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return _decode(resp.read(), resp.headers)
        except urllib.error.HTTPError as exc:
            body = ""
            try:
                body = _decode(exc.read(), exc.headers)
            except Exception:  # pragma: no cover - body is best-effort context
                pass
            finally:
                exc.close()
            # A 5xx can be a whole HTML page, and this text reaches the alert
            # and the run log's error_summary.
            if len(body) > ERROR_BODY_CHARS:
                body = body[:ERROR_BODY_CHARS] + "..."
            if exc.code in (401, 403):
                raise AuthError(f"{exc.code} rejected key {self.masked_key}: {body}", exc.code) from exc
            if exc.code == 404:
                raise NotFound(f"404 for {url}") from exc
            if exc.code == 429:
                raise RateLimited(f"429 from {url}: {body}", _retry_after_seconds(exc.headers)) from exc
            if exc.code >= 500:
                raise TransientError(f"{exc.code} from {url}: {body}") from exc
            raise ApiError(f"{exc.code} from {url}: {body}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise TransientError(f"network failure for {url}: {exc}") from exc
        # A body cut off mid-read: IncompleteRead is no OSError, and a
        # truncated gzip stream raises EOFError or zlib.error from decompress.
        except (http.client.HTTPException, EOFError, zlib.error) as exc:
            raise TransientError(f"incomplete response from {url}: {exc}") from exc
        except UnicodeDecodeError as exc:
            raise ApiError(f"undecodable body from {url}: {exc}") from exc

    def get_json(self, path: str) -> dict:
        """GET a path, retrying transient failures with exponential backoff."""
        url = f"{self.base_url}{path}"
        last: Exception | None = None
        for attempt in range(self.retries):
            try:
                return json.loads(self._request(url))
            except TransientError as exc:
                last = exc
                wait = _seconds_before_retry(exc, attempt)
                if wait is None:
                    break
                if attempt < self.retries - 1:
                    self._sleep(wait)
            except json.JSONDecodeError as exc:
                raise ApiError(f"malformed JSON from {url}: {exc}") from exc
        raise last  # type: ignore[misc]

    def get_outage_list(self) -> dict:
        return self.get_json("/outages")

    def get_outage_detail(self, outage_id: str) -> dict:
        return self.get_json(f"/outages/{outage_id}/")
