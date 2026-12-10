from pathlib import Path
import os

BASE_DIR = Path(__file__).resolve().parents[1]


class Config:
    """Minimal configuration for the UI prototype.

    The previous backend scaffold expected Config.BASE_DIR. Keeping it here makes
    the UI app safe to run even when callers still pass a config class while the
    backend modules remain placeholders.
    """

    BASE_DIR = BASE_DIR
    PLATFORM_ENV = os.getenv("PLATFORM_ENV", "development").strip().lower()
    SECRET_KEY = os.getenv("FLASK_SECRET_KEY", "ui-prototype-secret")
    PLATFORM_HOST = os.getenv("PLATFORM_HOST", "127.0.0.1")
    PLATFORM_PORT = int(os.getenv("PLATFORM_PORT", "8000"))
    TRUST_PROXY_COUNT = max(0, int(os.getenv("TRUST_PROXY_COUNT", "0")))
    PIPELINE_MAX_CONCURRENT = max(
        1, int(os.getenv("PIPELINE_MAX_CONCURRENT", "4"))
    )
    PIPELINE_MAX_QUEUED = max(
        PIPELINE_MAX_CONCURRENT,
        int(os.getenv("PIPELINE_MAX_QUEUED", "100")),
    )
    PIPELINE_TASK_SOFT_TIME_LIMIT = max(
        60, int(os.getenv("PIPELINE_TASK_SOFT_TIME_LIMIT", "3300"))
    )
    PIPELINE_TASK_TIME_LIMIT = max(
        PIPELINE_TASK_SOFT_TIME_LIMIT + 30,
        int(os.getenv("PIPELINE_TASK_TIME_LIMIT", "3600")),
    )

    SQLALCHEMY_DATABASE_URI = os.getenv(
        "DATABASE_URL",
        "sqlite:///" + str(BASE_DIR / "instance" / "app.db"),
    )
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    REMEMBER_COOKIE_HTTPONLY = True
    REMEMBER_COOKIE_SAMESITE = "Lax"
    SESSION_COOKIE_SECURE = os.getenv("COOKIE_SECURE", "false").lower() == "true"
    REMEMBER_COOKIE_SECURE = SESSION_COOKIE_SECURE

    PLATFORM_PUBLIC_URL = os.getenv("PLATFORM_PUBLIC_URL", "").strip().rstrip("/")
    SMTP_HOST = os.getenv("SMTP_HOST", "").strip()
    SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
    SMTP_FROM = os.getenv("SMTP_FROM", "").strip()
    SMTP_USERNAME = os.getenv("SMTP_USERNAME", "")
    SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "")
    SMTP_STARTTLS = os.getenv("SMTP_STARTTLS", "true").lower() in {"1", "true", "yes"}
    SMTP_SSL = os.getenv("SMTP_SSL", "false").lower() in {"1", "true", "yes"}
    SMTP_TIMEOUT = max(1, int(os.getenv("SMTP_TIMEOUT", "10")))
    # Flask-Mailman keeps the existing SMTP environment contract, so deployment
    # secrets don't need to be renamed during this refactor.
    MAIL_BACKEND = os.getenv(
        "MAIL_BACKEND", "smtp" if SMTP_HOST else "console"
    ).strip()
    MAIL_SERVER = SMTP_HOST or "localhost"
    MAIL_PORT = SMTP_PORT
    MAIL_DEFAULT_SENDER = SMTP_FROM or None
    MAIL_USERNAME = SMTP_USERNAME or None
    MAIL_PASSWORD = SMTP_PASSWORD or None
    MAIL_USE_TLS = SMTP_STARTTLS
    MAIL_USE_SSL = SMTP_SSL
    MAIL_TIMEOUT = SMTP_TIMEOUT

    # Flask-Security-Too is used as the identity/token foundation. The existing
    # application routes stay in place to preserve project-specific audit and UI.
    SECURITY_PASSWORD_SALT = os.getenv("SECURITY_PASSWORD_SALT", "").strip()
    SECURITY_CONFIRMABLE = True
    SECURITY_RECOVERABLE = True
    SECURITY_REGISTERABLE = True
    SECURITY_USERNAME_ENABLE = False
    SECURITY_EMAIL_VALIDATOR_ARGS = {"check_deliverability": False}
    SECURITY_RETURN_GENERIC_RESPONSES = True
    SECURITY_AUTO_LOGIN_AFTER_CONFIRM = False
    SECURITY_SEND_REGISTER_EMAIL = False
    SECURITY_JOIN_USER_ROLES = False
    RATELIMIT_STORAGE_URI = os.getenv("REDIS_URL", "memory://").strip() or "memory://"
    RATELIMIT_HEADERS_ENABLED = True
    KUBERNETES_QUOTA_SYNC_ENABLED = os.getenv(
        "KUBERNETES_QUOTA_SYNC_ENABLED", "true"
    ).lower() in {"1", "true", "yes"}
    EMAIL_VERIFICATION_TOKEN_TTL_SECONDS = max(
        300, int(os.getenv("EMAIL_VERIFICATION_TOKEN_TTL_SECONDS", "3600"))
    )
    EMAIL_VERIFICATION_RESEND_COOLDOWN_SECONDS = max(
        1, int(os.getenv("EMAIL_VERIFICATION_RESEND_COOLDOWN_SECONDS", "60"))
    )
    EMAIL_VERIFICATION_MAX_SENDS_PER_HOUR = max(
        1, int(os.getenv("EMAIL_VERIFICATION_MAX_SENDS_PER_HOUR", "5"))
    )
    EMAIL_VERIFICATION_MAX_SENDS_PER_IP_HOUR = max(
        1, int(os.getenv("EMAIL_VERIFICATION_MAX_SENDS_PER_IP_HOUR", "20"))
    )
    PASSWORD_RESET_TOKEN_TTL_SECONDS = max(
        300, int(os.getenv("PASSWORD_RESET_TOKEN_TTL_SECONDS", "3600"))
    )
    PASSWORD_RESET_COOLDOWN_SECONDS = max(
        1, int(os.getenv("PASSWORD_RESET_COOLDOWN_SECONDS", "60"))
    )
    PASSWORD_RESET_MAX_SENDS_PER_HOUR = max(
        1, int(os.getenv("PASSWORD_RESET_MAX_SENDS_PER_HOUR", "5"))
    )
    PASSWORD_RESET_MAX_SENDS_PER_IP_HOUR = max(
        1, int(os.getenv("PASSWORD_RESET_MAX_SENDS_PER_IP_HOUR", "20"))
    )
    LOGIN_MAX_FAILED_ATTEMPTS = max(
        2, int(os.getenv("LOGIN_MAX_FAILED_ATTEMPTS", "5"))
    )
    LOGIN_FAILURE_WINDOW_SECONDS = max(
        60, int(os.getenv("LOGIN_FAILURE_WINDOW_SECONDS", "900"))
    )
    LOGIN_LOCKOUT_SECONDS = max(
        60, int(os.getenv("LOGIN_LOCKOUT_SECONDS", "900"))
    )
    API_TOKEN_RATE_LIMIT_PER_MINUTE = max(
        1, int(os.getenv("API_TOKEN_RATE_LIMIT_PER_MINUTE", "60"))
    )
    ALLOW_LEGACY_API_TOKEN = os.getenv(
        "ALLOW_LEGACY_API_TOKEN",
        "false" if PLATFORM_ENV == "production" else "true",
    ).lower() in {"1", "true", "yes"}
    SCALE_MAX_REPLICAS = max(1, int(os.getenv("SCALE_MAX_REPLICAS", "100")))

    # Prometheus & Grafana — monitoring stack URLs
    PROMETHEUS_URL = os.getenv("PROMETHEUS_URL", "http://localhost:30900")
    GRAFANA_URL = os.getenv("GRAFANA_URL", "http://localhost:30300")
    GRAFANA_API_KEY = os.getenv("GRAFANA_API_KEY", "")

    @classmethod
    def validate_production(cls) -> None:
        """Reject unsafe defaults when the process is explicitly production."""
        if str(cls.PLATFORM_ENV).lower() != "production":
            return
        if not cls.SECRET_KEY or cls.SECRET_KEY in {
            "ui-prototype-secret",
            "change-me",
        }:
            raise RuntimeError(
                "FLASK_SECRET_KEY must be set to a strong non-default value "
                "when PLATFORM_ENV=production."
            )
        if not cls.SESSION_COOKIE_SECURE or not cls.REMEMBER_COOKIE_SECURE:
            raise RuntimeError(
                "COOKIE_SECURE must be true when PLATFORM_ENV=production."
            )
        database_url = str(cls.SQLALCHEMY_DATABASE_URI or "").lower()
        if not database_url.startswith(("postgresql://", "postgresql+")):
            raise RuntimeError(
                "DATABASE_URL must use PostgreSQL when PLATFORM_ENV=production."
            )
        if not os.getenv("REDIS_URL", "").strip():
            raise RuntimeError(
                "REDIS_URL must be configured when PLATFORM_ENV=production."
            )
        if not cls.PLATFORM_PUBLIC_URL.startswith("https://"):
            raise RuntimeError(
                "PLATFORM_PUBLIC_URL must be an HTTPS URL in production."
            )
        if not cls.SMTP_HOST or not cls.SMTP_FROM:
            raise RuntimeError(
                "SMTP_HOST and SMTP_FROM are required for account verification "
                "when PLATFORM_ENV=production."
            )
        if (
            len(cls.SECURITY_PASSWORD_SALT) < 32
            or cls.SECURITY_PASSWORD_SALT == cls.SECRET_KEY
        ):
            raise RuntimeError(
                "SECURITY_PASSWORD_SALT must be a distinct secret of at least "
                "32 characters in production."
            )
        api_token = os.getenv("PLATFORM_API_TOKEN", "")
        if api_token and len(api_token) < 32:
            raise RuntimeError(
                "PLATFORM_API_TOKEN must contain at least 32 characters in production."
            )
