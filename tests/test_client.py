import gzip
import http.client
import io
import unittest
import urllib.error
from unittest import mock

from esb_outages.client import MAX_RETRY_AFTER_S, ApiError, AuthError, EsbClient, RateLimited, TransientError


class _Response:
    def __init__(self, read, encoding="gzip"):
        self._read = read
        self.headers = {"Content-Encoding": encoding}

    def read(self):
        return self._read()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _raise(exc):
    def read():
        raise exc

    return read


class TestFailuresStayInTheTaxonomy(unittest.TestCase):
    """Anything else escapes the run: no run record, no heartbeat, a traceback."""

    def request(self, response):
        client = EsbClient(retries=1, sleep=lambda s: None)
        with mock.patch("urllib.request.urlopen", return_value=response):
            return client.get_json("/outages")

    def test_a_body_cut_off_mid_read_is_transient(self):
        with self.assertRaises(TransientError):
            self.request(_Response(_raise(http.client.IncompleteRead(b"{"))))

    def test_a_truncated_gzip_body_is_transient(self):
        cut = gzip.compress(b'{"outageMessage": []}')[:-8]
        with self.assertRaises(TransientError):
            self.request(_Response(lambda: cut))

    def test_a_body_that_is_not_utf8_is_an_api_error(self):
        with self.assertRaises(ApiError):
            self.request(_Response(lambda: b"\xff\xfe", encoding=""))


def _rate_limited(retry_after=None):
    headers = {} if retry_after is None else {"Retry-After": retry_after}
    return urllib.error.HTTPError("https://api.esb.ie/outages", 429, "Too Many Requests", headers, io.BytesIO(b""))


class TestRateLimit(unittest.TestCase):
    def setUp(self):
        self.waits = []
        self.client = EsbClient(retries=3, sleep=self.waits.append)

    def get(self, *responses):
        with mock.patch("urllib.request.urlopen", side_effect=responses):
            return self.client.get_json("/outages")

    def test_a_429_is_tried_again_after_the_wait_the_server_asked_for(self):
        listed = _Response(lambda: b'{"outageMessage": []}', encoding="")
        self.assertEqual(self.get(_rate_limited("7"), listed), {"outageMessage": []})
        self.assertEqual(self.waits, [7.0])

    def test_a_429_that_names_no_wait_backs_off_like_any_transient_failure(self):
        with self.assertRaises(RateLimited):
            self.get(_rate_limited(), _rate_limited(), _rate_limited())
        first_wait, second_wait = self.waits
        self.assertTrue(1 <= first_wait < 2 and 2 <= second_wait < 3)

    def test_a_429_that_asks_for_longer_than_a_run_can_wait_fails_at_once(self):
        with self.assertRaises(TransientError):
            self.get(_rate_limited(str(MAX_RETRY_AFTER_S + 1)))
        self.assertEqual(self.waits, [])

    def test_a_retry_after_that_is_not_whole_seconds_is_read_as_no_answer(self):
        for value in ("Wed, 31 Dec 2026 09:00:00 GMT", "\u00b2"):
            with self.subTest(value=value), self.assertRaises(RateLimited) as caught:
                self.get(*[_rate_limited(value)] * 3)
            self.assertIsNone(caught.exception.retry_after_s)


class TestRejectedKey(unittest.TestCase):
    def test_a_401_and_a_403_both_say_the_key_was_rejected(self):
        for status in (401, 403):
            refusal = urllib.error.HTTPError(
                "https://api.esb.ie/outages", status, "Refused", {}, io.BytesIO(b"no access")
            )
            waits = []
            client = EsbClient(retries=3, sleep=waits.append)
            with (
                self.subTest(status=status),
                mock.patch("urllib.request.urlopen", side_effect=refusal),
                self.assertRaises(AuthError) as caught,
            ):
                client.get_json("/outages")
            self.assertEqual(caught.exception.http_status, status)
            self.assertIn(f"{status} rejected key", str(caught.exception))
            self.assertEqual(waits, [])


class TestErrorText(unittest.TestCase):
    def test_a_server_error_page_is_cut_short_in_the_message(self):
        page = "<html>" + "x" * 50_000 + "</html>"
        error = urllib.error.HTTPError(
            "https://api.esb.ie/outages",
            503,
            "Service Unavailable",
            {},
            io.BytesIO(page.encode()),
        )
        client = EsbClient(retries=1, sleep=lambda s: None)
        with (
            mock.patch("urllib.request.urlopen", side_effect=error),
            self.assertRaises(TransientError) as caught,
        ):
            client.get_json("/outages")
        self.assertLess(len(str(caught.exception)), 400)


if __name__ == "__main__":
    unittest.main()
