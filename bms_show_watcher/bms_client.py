"""Small HTTP client for the public BMS synopsis and showtimes endpoints."""

import time

from curl_cffi import requests


SYNOPSIS_URL = "https://in.bookmyshow.com/api/movies/v1/synopsis/init/dynamic"
V5_URL = (
    "https://in.bookmyshow.com/api/movies-data/v5/"
    "showtimes-by-event/primary-dynamic"
)


class BmsClient:
    def __init__(self, settings):
        self.settings = settings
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

    def _get_json(self, url, params, referer, label):
        # Keep requests sequential and spaced; on 429, stop this watch cycle
        # and allow the next scheduled run to retry instead of adding load.
        time.sleep(max(0.0, self.settings.request_delay_seconds))
        try:
            response = self.session.get(
                url,
                params=params,
                headers={"Referer": referer},
                timeout=self.settings.request_timeout,
            )
        except requests.RequestException as exc:
            print(f"[BMS] {label} request failed: {exc}")
            return None

        print(f"[BMS] {label} HTTP {response.status_code}")
        if response.status_code == 429:
            retry_after = response.headers.get("Retry-After")
            suffix = f"; Retry-After={retry_after}s" if retry_after else ""
            print(f"[BMS] Rate limited{suffix}; skipping this request until next run.")
            return None
        if response.status_code != 200:
            print(f"[BMS] Response: {response.text[:500]}")
            return None
        if "json" not in response.headers.get("content-type", "").lower():
            print(f"[BMS] Expected JSON, received {response.headers.get('content-type', '?')}.")
            return None
        try:
            return response.json()
        except ValueError:
            print(f"[BMS] Could not decode JSON for {label}.")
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
