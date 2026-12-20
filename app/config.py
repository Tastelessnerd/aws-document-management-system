"""Configuration loaded from environment variables.

In production (EC2) the variables come from /opt/dms/.env via the systemd unit.
Locally, the `flask` CLI loads a `.env` file automatically.
"""

from __future__ import annotations

import os
from datetime import timedelta
from pathlib import Path

from sqlalchemy.engine import URL

BASE_DIR = Path(__file__).resolve().parent.parent


def env_bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def env_int(name: str, default: int) -> int:
    value = os.getenv(name)
    if value is None or value.strip() == "":
        return default
    try:
        return int(value)
    except ValueError as exc:
        raise RuntimeError(f"Environment variable {name} must be an integer, got {value!r}") from exc


def build_database_uri() -> str | URL:
    """Return the SQLAlchemy URI.

    Priority:
      1. DATABASE_URL (full URI, handy for local Postgres or tests)
      2. DB_HOST + DB_* variables (Amazon RDS for PostgreSQL, TLS enforced)
      3. A local SQLite file (quick local development only)
    """
    explicit = os.getenv("DATABASE_URL")
    if explicit:
        return explicit

    host = os.getenv("DB_HOST")
    if not host:
        return f"sqlite:///{BASE_DIR / 'local-dev.db'}"

    query = {"sslmode": os.getenv("DB_SSLMODE", "require")}
    root_cert = os.getenv("DB_SSLROOTCERT")
    if root_cert:
        query["sslrootcert"] = root_cert

    # URL.create handles special characters in the password safely.
    return URL.create(
        "postgresql+psycopg2",
        username=os.getenv("DB_USER", "dms_admin"),
        password=os.getenv("DB_PASSWORD"),
        host=host,
        port=env_int("DB_PORT", 5432),
        database=os.getenv("DB_NAME", "dms"),
        query=query,
    )


def config_from_env() -> dict:
    app_env = os.getenv("APP_ENV", "production").lower()
    secret_key = os.getenv("SECRET_KEY")
    if not secret_key:
        if app_env == "development":
            secret_key = "dev-only-insecure-secret-key"
        else:
            raise RuntimeError(
                "SECRET_KEY is not set. Generate one with: "
                "python3 -c 'import secrets; print(secrets.token_hex(32))'"
            )

    max_upload_mb = env_int("MAX_UPLOAD_MB", 25)

    return {
        "APP_NAME": os.getenv("APP_NAME", "DocVault"),
        "APP_ENV": app_env,
        "SECRET_KEY": secret_key,
        # --- Database (Amazon RDS for PostgreSQL) ---
        "SQLALCHEMY_DATABASE_URI": build_database_uri(),
        "SQLALCHEMY_ENGINE_OPTIONS": {"pool_pre_ping": True, "pool_recycle": 1800},
        # --- Storage (Amazon S3 + AWS KMS) ---
        "AWS_REGION": os.getenv("AWS_REGION", "ap-south-1"),
        "S3_BUCKET": os.getenv("S3_BUCKET", ""),
        "KMS_KEY_ARN": os.getenv("KMS_KEY_ARN", ""),
        "S3_ENDPOINT_URL": os.getenv("S3_ENDPOINT_URL") or None,
        "PRESIGNED_URL_EXPIRY": env_int("PRESIGNED_URL_EXPIRY", 60),
        # --- Upload limits ---
        "MAX_UPLOAD_MB": max_upload_mb,
        # Allow a little headroom for the other multipart form fields.
        "MAX_CONTENT_LENGTH": (max_upload_mb + 1) * 1024 * 1024,
        "USER_QUOTA_MB": env_int("USER_QUOTA_MB", 500),
        # --- Sessions & cookies ---
        "SESSION_COOKIE_HTTPONLY": True,
        "SESSION_COOKIE_SAMESITE": "Lax",
        "SESSION_COOKIE_SECURE": env_bool("SESSION_COOKIE_SECURE", False),
        "PERMANENT_SESSION_LIFETIME": timedelta(hours=env_int("SESSION_HOURS", 8)),
        "WTF_CSRF_TIME_LIMIT": None,  # token lives as long as the session
        # --- Brute-force protection ---
        "RATELIMIT_ENABLED": env_bool("RATELIMIT_ENABLED", True),
        "RATELIMIT_STORAGE_URI": os.getenv("RATELIMIT_STORAGE_URI", "memory://"),
        "LOGIN_RATE_LIMIT": os.getenv("LOGIN_RATE_LIMIT", "10 per minute"),
        # --- Display ---
        "DISPLAY_TIMEZONE": os.getenv("DISPLAY_TIMEZONE", "UTC"),
    }
