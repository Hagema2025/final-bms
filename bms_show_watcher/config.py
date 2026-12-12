from dataclasses import dataclass
import os


@dataclass(frozen=True)
class Settings:
    region_code: str = "CHEN"
    region_slug: str = "chennai"
    latitude: str = "13.056"
    longitude: str = "80.206"
    geohash: str = "tf3"
    request_timeout: int = 25
    request_delay_seconds: float = 5.0
    request_retries: int = 3
    retry_delay_seconds: float = 5.0
    synopsis_cache_seconds: int = 900
    budget_max_price: float = 130.0
    ntfy_url: str = ""
    ntfy_topic: str = ""
    autolock_topic: str = ""
    ntfy_error_topic: str = ""
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""

    @classmethod
    def from_env(cls):
        return cls(
            region_code=os.getenv("BMS_REGION_CODE", "CHEN").strip().upper(),
            region_slug=os.getenv("BMS_REGION_SLUG", "chennai").strip().lower(),
            latitude=os.getenv("BMS_LATITUDE", "13.056").strip(),
            longitude=os.getenv("BMS_LONGITUDE", "80.206").strip(),
            geohash=os.getenv("BMS_GEOHASH", "tf3").strip(),
            request_timeout=int(os.getenv("BMS_REQUEST_TIMEOUT", "25")),
            request_delay_seconds=float(os.getenv("BMS_REQUEST_DELAY", "5")),
            request_retries=max(0, int(os.getenv("BMS_REQUEST_RETRIES", "3"))),
            retry_delay_seconds=max(0.0, float(os.getenv("BMS_RETRY_DELAY", "5"))),
            synopsis_cache_seconds=int(os.getenv("BMS_SYNOPSIS_CACHE_SECONDS", "900")),
            budget_max_price=float(os.getenv("BUDGET_MAX_PRICE", "130")),
            ntfy_url=os.getenv("NTFY_URL", "").strip().rstrip("/"),
            ntfy_topic=os.getenv("NTFY_TOPIC", "").strip().strip("/"),
            autolock_topic=os.getenv("NTFY_AUTOLOCK_TOPIC", "").strip().strip("/"),
            ntfy_error_topic=os.getenv("NTFY_ERROR_TOPIC", "").strip().strip("/"),
            telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
            telegram_chat_id=(os.getenv("GROUP_CHAT_ID") or os.getenv("TELEGRAM_CHAT_ID", "")).strip(),
        )
