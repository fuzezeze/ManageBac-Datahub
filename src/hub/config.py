from functools import lru_cache
from zoneinfo import ZoneInfo

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_env: str = "development"
    school_id: str = "school"
    school_timezone: str = "Asia/Hong_Kong"
    school_timezone_confirmed: bool = True
    cursor_secret: str = Field(min_length=16)

    database_url_migrate: str
    database_url_sync: str
    database_url_api: str
    database_url_auth: str
    database_url_admin: str
    database_url_analytics: str
    database_ssl_ca: str = ""

    mb_auth_mode: str = "fixture"
    mb_api_base_url: str = ""
    mb_api_prefix: str = "/v2p3"
    mb_token: str = ""
    mb_client_id: str = ""
    mb_client_secret: str = ""
    mb_rate_limit_per_minute: int = 180
    mb_allow_fixture: bool = False

    admin_email: str = "admin@example.com"
    admin_password: str = ""
    cookie_secure: bool = False
    trust_proxy: bool = False
    cors_origins: str = "http://127.0.0.1:5173,http://localhost:5173"

    page_size_default: int = 100
    page_size_max: int = 200
    attendance_max_days: int = 31
    attendance_lookback_days: int = 7
    attendance_daily_hour: int = 3
    attendance_daily_minute: int = 0
    # Monday is 0 and Sunday is 6, matching datetime.weekday().
    attendance_weekly_weekday: int = 6
    attendance_weekly_hour: int = 4
    attendance_weekly_minute: int = 0
    attendance_weekly_lookback_days: int = 30
    freshness_hours: int = 36
    attendance_freshness_hours: int = 6
    strict_freshness: bool = False

    # None keeps the rows permanently. The school chose not to expire raw responses or audit logs.
    raw_retention_days: int | None = None
    audit_retention_days: int | None = None

    @field_validator("attendance_daily_hour", "attendance_weekly_hour")
    @classmethod
    def _clock_hour(cls, value: int) -> int:
        if not 0 <= value <= 23:
            raise ValueError("hour must be from 0 to 23")
        return value

    @field_validator("attendance_daily_minute", "attendance_weekly_minute")
    @classmethod
    def _clock_minute(cls, value: int) -> int:
        if not 0 <= value <= 59:
            raise ValueError("minute must be from 0 to 59")
        return value

    @field_validator("attendance_weekly_weekday")
    @classmethod
    def _weekday(cls, value: int) -> int:
        if not 0 <= value <= 6:
            raise ValueError("weekday must be from 0 (Monday) to 6 (Sunday)")
        return value

    @field_validator("attendance_lookback_days", "attendance_weekly_lookback_days")
    @classmethod
    def _lookback(cls, value: int) -> int:
        if not 0 <= value <= 369:
            raise ValueError("lookback must leave at most 370 calendar days")
        return value

    @field_validator("raw_retention_days", "audit_retention_days", mode="before")
    @classmethod
    def _empty_int(cls, value):
        if value == "" or value is None:
            return None
        return value

    worker_lease_seconds: int = 60
    max_transient_attempts: int = 5
    max_rate_limit_attempts: int = 20

    @field_validator("mb_auth_mode")
    @classmethod
    def _auth_mode(cls, value: str) -> str:
        mode = value.lower()
        if mode not in {"fixture", "token", "oauth"}:
            raise ValueError("MB_AUTH_MODE must be fixture, token, or oauth")
        return mode

    @field_validator("mb_api_prefix")
    @classmethod
    def _prefix(cls, value: str) -> str:
        prefix = value if value.startswith("/") else f"/{value}"
        return prefix.rstrip("/")

    def zone(self) -> ZoneInfo:
        return ZoneInfo(self.school_timezone)

    def cors_origin_list(self) -> list[str]:
        return [item.strip() for item in self.cors_origins.split(",") if item.strip()]

    def fixture_allowed(self) -> bool:
        if self.mb_auth_mode != "fixture":
            return True
        return self.app_env != "production" or self.mb_allow_fixture

    def url_for(self, role: str) -> str:
        return {
            "migrate": self.database_url_migrate,
            "sync": self.database_url_sync,
            "api": self.database_url_api,
            "auth": self.database_url_auth,
            "admin": self.database_url_admin,
            "analytics": self.database_url_analytics,
        }[role]


@lru_cache
def get_settings() -> Settings:
    return Settings()
