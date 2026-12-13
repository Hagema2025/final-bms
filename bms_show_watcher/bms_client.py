"""Small HTTP client for the public BMS synopsis and showtimes endpoints."""

import html
import re
import time

from curl_cffi import requests


SYNOPSIS_URL = "https://in.bookmyshow.com/api/movies/v1/synopsis/init/dynamic"
V5_URL = (
    "https://in.bookmyshow.com/api/movies-data/v5/"
    "showtimes-by-event/primary-dynamic"
)


class BmsClient:
    def __init__(self, settings, bms_id=""):
        self.settings = settings
        self.bms_id = str(bms_id or "")
        self.last_error = ""
        self.session = requests.Session(impersonate="chrome")
        self.session.headers.update({
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/128.0.0.0 Safari/537.36"
            ),
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "en-US,en;q=0.9",
            "x-app-code": "WEB",
            "x-platform": "WEB",
            "x-platform-code": "WEB",
            "x-region-code": settings.region_code,
            "x-region-slug": settings.region_slug,
            "x-geohash": settings.geohash,
            "x-latitude": settings.latitude,
            "x-longitude": settings.longitude,
            "x-location-selection": "manual",
        })

    def close(self):
        self.session.close()

    def _retry_wait(self, retry_number, response=None):
        wait_seconds = max(0.0, self.settings.retry_delay_seconds * retry_number)
        retry_after = response.headers.get("Retry-After", "") if response is not None else ""
        try:
            retry_after_seconds = max(0.0, float(retry_after))
        except (TypeError, ValueError):
            retry_after_seconds = 0.0
        return min(60.0, max(wait_seconds, retry_after_seconds))

    @staticmethod
    def _response_error(response):
        body = str(response.text or "")
        title_match = re.search(r"<title[^>]*>(.*?)</title>", body, re.IGNORECASE | re.DOTALL)
        title = html.unescape(title_match.group(1)) if title_match else ""
        body = re.sub(r"<(script|style)\b[^>]*>.*?</\1>", " ", body, flags=re.IGNORECASE | re.DOTALL)
        body = html.unescape(re.sub(r"<[^>]+>", " ", body))
        body = " ".join(body.split())
        if title:
            title = " ".join(title.split())
            if body.casefold().startswith(title.casefold()):
                body = body[len(title):].strip(" :-")
            detail = f"{title}: {body}" if body else title
        else:
            detail = body
        return f"HTTP {response.status_code}" + (f" — {detail[:280]}" if detail else "")

    def _get_json(self, url, params, referer, label):
        self.last_error = ""
        attempts = max(0, int(self.settings.request_retries)) + 1
        next_wait_override = None
        for attempt in range(attempts):
            if attempt == 0:
                wait_seconds = max(0.0, self.settings.request_delay_seconds)
            else:
                wait_seconds = (
                    next_wait_override
                    if next_wait_override is not None
                    else max(0.0, self.settings.retry_delay_seconds * attempt)
                )
            if wait_seconds:
                time.sleep(wait_seconds)

            try:
                request_headers = {"Referer": referer}
                bms_id = self.session.cookies.get("bmsId") or self.bms_id
                if bms_id:
                    request_headers["x-bms-id"] = bms_id
                print(
                    f"[BMS] {label} request x-bms-id="
                    f"{'present' if bms_id else 'missing'} (attempt {attempt + 1}/{attempts})"
                )
                response = self.session.get(
                    url,
                    params=params,
                    headers=request_headers,
                    timeout=self.settings.request_timeout,
                )
            except requests.RequestException as exc:
                if attempt + 1 < attempts:
                    retry_wait = self._retry_wait(attempt + 1)
                    next_wait_override = retry_wait
                    print(f"[BMS] {label} request failed ({exc}); retrying after {retry_wait:g}s.")
                    continue
                self.last_error = f"Network error after {attempts} attempt(s): {exc}"
                print(f"[BMS] {label} request failed after {attempts} attempt(s): {exc}")
                return None

            print(f"[BMS] {label} HTTP {response.status_code} (attempt {attempt + 1}/{attempts})")
            retryable = (
                response.status_code in {403, 429}
                or 500 <= response.status_code <= 599
            )
            if retryable and attempt + 1 < attempts:
                wait_seconds = self._retry_wait(attempt + 1, response)
                next_wait_override = wait_seconds
                print(f"[BMS] Retryable HTTP {response.status_code}; retrying after {wait_seconds:g}s.")
                continue

            if response.status_code != 200:
                if response.status_code == 429:
                    retry_after = response.headers.get("Retry-After")
                    suffix = f"; Retry-After={retry_after}s" if retry_after else ""
                    print(f"[BMS] Rate limited{suffix}; skipping this request until next run.")
                self.last_error = self._response_error(response)
                print(f"[BMS] Response: {self.last_error}")
                return None
            if "json" not in response.headers.get("content-type", "").lower():
                if attempt + 1 < attempts:
                    wait_seconds = self._retry_wait(attempt + 1)
                    next_wait_override = wait_seconds
                    print(f"[BMS] {label} returned non-JSON; retrying after {wait_seconds:g}s.")
                    continue
                self.last_error = (
                    f"{self._response_error(response)}; expected JSON, received "
                    f"{response.headers.get('content-type', '?')}"
                )
                print(f"[BMS] {self.last_error}")
                return None
            try:
                payload = response.json()
            except ValueError:
                if attempt + 1 < attempts:
                    wait_seconds = self._retry_wait(attempt + 1)
                    next_wait_override = wait_seconds
                    print(f"[BMS] {label} returned invalid JSON; retrying after {wait_seconds:g}s.")
                    continue
                self.last_error = f"{self._response_error(response)} — invalid JSON response"
                print(f"[BMS] Could not decode JSON for {label}: {self.last_error}")
                return None
            if not payload:
                if attempt + 1 < attempts:
                    wait_seconds = self._retry_wait(attempt + 1)
                    next_wait_override = wait_seconds
                    print(f"[BMS] {label} returned empty data; retrying after {wait_seconds:g}s.")
                    continue
                self.last_error = f"HTTP {response.status_code} — empty JSON response after {attempts} attempt(s)"
                print(f"[BMS] {label} returned empty data after {attempts} attempt(s).")
                return None
            return payload
        return None

    def warm_page(self, event_code, movie_url=""):
        referer = movie_url or (
            f"https://in.bookmyshow.com/movies/"
            f"{self.settings.region_slug}/{event_code}"
        )
        try:
            response = self.session.get(referer, timeout=self.settings.request_timeout)
            print(f"[BMS] Movie page HTTP {response.status_code}")
        except requests.RequestException as exc:
            print(f"[BMS] Movie page request failed: {exc}")
        return referer

    @staticmethod
    def probe_homepage_bms_id(settings):
        """Visit the BMS home page once per runner cycle and return its bmsId cookie."""
        session = requests.Session(impersonate="chrome")
        session.headers.update({
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/128.0.0.0 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        })
        try:
            response = session.get(
                "https://in.bookmyshow.com/",
                timeout=settings.request_timeout,
            )
            bms_id = session.cookies.get("bmsId") or ""
            print(
                f"[BMS] Home page HTTP {response.status_code}; "
                f"bmsId={'present' if bms_id else 'missing'}"
            )
            return bms_id
        except requests.RequestException as exc:
            print(f"[BMS] Home page request failed: {exc}; bmsId=missing")
            return ""
        finally:
            session.close()

    def fetch_synopsis(self, event_code, referer):
        params = {
            "eventcode": event_code,
            "channel": "web",
            "isdesktop": "true",
            "isRnROnly": "false",
            "regionCode": self.settings.region_code,
        }
        return self._get_json(SYNOPSIS_URL, params, referer, "synopsis")

    def fetch_v5(self, event_code, language, date_code, referer):
        params = {
            "etCodes": "*",
            "isDesktop": "true",
            "regionCode": self.settings.region_code,
            "xLocationShared": "false",
            "memberId": "",
            "lsId": "",
            "subCode": "",
            "appCode": "WEB",
            "language": language.lower(),
            "refEventCode": event_code,
        }
        # Omit dateCode for BMS's default-date response.
        if date_code:
            params["dateCode"] = str(date_code)
        return self._get_json(V5_URL, params, referer, f"V5 {language} {date_code or '(default)'}")
