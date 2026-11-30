"""Application settings, loaded from environment variables / .env.

Twapza-specific settings use the ``TWAPZA_`` prefix. A few well-known variables
(``ANTHROPIC_API_KEY``, ``REDIS_URL``) are read without a prefix.
"""

from functools import lru_cache
from pathlib import Path

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ALLOWED_EXTENSIONS = ("mp4", "mov", "mkv")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="TWAPZA_",
        env_file=("../.env", ".env"),  # repo root (when run from backend/) or cwd
        extra="ignore",
        populate_by_name=True,
    )

    # External services
    anthropic_api_key: SecretStr | None = Field(default=None, validation_alias="ANTHROPIC_API_KEY")
    claude_model: str = "claude-sonnet-5-5"
    claude_effort: str = "high"  # low | medium | high | xhigh | max
    claude_concurrency: int = 4
    redis_url: str = Field(default="redis://localhost:6379/0", validation_alias="REDIS_URL")

    # Storage
    storage_backend: str = "local"
    storage_root: Path = Path("./data/storage")
    database_url: str = "sqlite:///./data/twapza.db"

    # Limits
    max_upload_gb: float = 20
    max_duration_min: float = 180
    chunk_size_mb: int = 16
    retention_hours: float = 24

    # Processing
    proxy_height: int = 720
    export_preset: str = "veryfast"
    export_crf: int = 20

    # Transcription
    transcriber: str = "faster_whisper"
    whisper_model: str = "small"
    whisper_device: str = "cpu"
    whisper_compute_type: str = "int8"
    whisper_language: str | None = None  # None = auto-detect
    whisper_model_dir: Path = Path("./data/models")

    # Simple clipping
    snap_window_seconds: float = 5.0
    min_clip_seconds: float = 15
    max_clip_seconds: float = 180

    # AI highlights
    highlight_chunk_seconds: float = 480
    highlight_overlap_seconds: float = 60
    highlights_per_chunk: int = 5
    max_highlights: int = 30
    highlight_min_seconds: float = 15
    highlight_max_seconds: float = 90
    job_timeout_seconds: int = 6 * 60 * 60
    queue_name: str = "twapza"

    # YouTube links
    youtube_enabled: bool = True
    youtube_max_height: int = 1080
    # Getting past YouTube's "confirm you're not a bot" on server networks (any combination):
    # a proof-of-origin token helper (the twapza-pot service in docker-compose.yml sets this),
    youtube_pot_url: str | None = None
    # a cookies.txt (Netscape format) from a separate, throwaway logged-in YouTube account,
    youtube_cookies_file: str | None = None
    # and/or a proxy, e.g. a residential one: http://user:password@host:port
    youtube_proxy: SecretStr | None = None

    # Cleanup scheduler
    cleanup_interval_seconds: int = 15 * 60

    # Accounts
    # Where people open Twapza (links in emails, checkout return URLs). https:// also makes the
    # login cookie Secure.
    public_url: str = "http://localhost:8080"
    session_days: int = 30
    # New accounts must click a link in a confirmation email before they can add videos.
    email_verification: bool = True
    # Error reporting (Sentry or a compatible service such as GlitchTip). Empty = off.
    sentry_dsn: str | None = None
    sentry_environment: str = "production"
    # Reverse proxies in front of the API that add X-Forwarded-For (nginx = 1, Caddy + nginx = 2).
    trusted_proxy_hops: int = 1
    # Password-reset emails. Without an SMTP host the link is written to the API log instead.
    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_username: str | None = None
    smtp_password: SecretStr | None = None
    smtp_from: str = "Twapza <no-reply@localhost>"
    smtp_starttls: bool = True

    # Payments (Creem, merchant of record: it sells to your customers and handles VAT/sales tax).
    # Without an API key, paid plans can't be bought (plans can still be set by hand with
    # `python -m twapza.users set-plan`). `python -m twapza.creem_setup` creates the products and
    # prints the values to put here. A creem_test_… key talks to Creem's test environment.
    creem_api_key: SecretStr | None = None
    creem_webhook_secret: SecretStr | None = None
    # Product IDs of the four subscription products (prod_…)
    creem_product_creator_monthly: str | None = None
    creem_product_creator_yearly: str | None = None
    creem_product_pro_monthly: str | None = None
    creem_product_pro_yearly: str | None = None

    @field_validator("creem_product_creator_monthly", "creem_product_creator_yearly", "creem_product_pro_monthly",
                     "creem_product_pro_yearly", mode="before")
    @classmethod
    def _clean_product_id(cls, value: object) -> object:
        """IDs never contain spaces or '#': drop anything glued on, like a comment pasted onto the
        same line in .env (``prod_123# low | medium …``)."""
        if isinstance(value, str):
            value = value.split("#", 1)[0].strip()
            return value.split()[0] if value else None
        return value

    @property
    def billing_enabled(self) -> bool:
        return bool(self.creem_api_key and self.creem_api_key.get_secret_value())

    @property
    def creem_test_mode(self) -> bool:
        key = self.creem_api_key.get_secret_value() if self.creem_api_key else ""
        return key.startswith("creem_test_")

    @property
    def prices(self) -> dict[tuple[str, str], str]:
        """(plan, period) -> Creem product ID, for the ones that are configured."""
        out = {
            ("creator", "monthly"): self.creem_product_creator_monthly,
            ("creator", "yearly"): self.creem_product_creator_yearly,
            ("pro", "monthly"): self.creem_product_pro_monthly,
            ("pro", "yearly"): self.creem_product_pro_yearly,
        }
        return {k: str(v).strip() for k, v in out.items() if v and str(v).strip()}

    @property
    def max_upload_bytes(self) -> int:
        return int(self.max_upload_gb * 1024**3)

    @property
    def max_duration_seconds(self) -> float:
        return self.max_duration_min * 60

    @property
    def chunk_size_bytes(self) -> int:
        return self.chunk_size_mb * 1024**2


@lru_cache
def get_settings() -> Settings:
    return Settings()
