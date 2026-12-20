"""DocVault - a document management system on AWS (EC2, S3, RDS, IAM, KMS)."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import click
from flask import Flask, flash, jsonify, redirect, render_template, request
from flask_login import current_user
from flask_wtf.csrf import CSRFError
from sqlalchemy import text
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix

from .config import config_from_env
from .extensions import csrf, db, limiter, login_manager

CSP = (
    "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
    "object-src 'none'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
)


def create_app(overrides: dict | None = None) -> Flask:
    app = Flask(__name__)
    app.config.update(config_from_env())
    app.config.update(overrides or {})

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )

    # Nginx sits in front of Gunicorn: trust exactly one proxy hop for client IP / scheme.
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)

    db.init_app(app)
    csrf.init_app(app)
    limiter.init_app(app)
    login_manager.init_app(app)
    login_manager.login_view = "auth.login"
    login_manager.login_message = "Please sign in to continue."
    login_manager.login_message_category = "info"
    login_manager.session_protection = "basic"

    from .models import User

    @login_manager.user_loader
    def load_user(user_id: str):
        return db.session.get(User, int(user_id)) if user_id.isdigit() else None

    from .auth.routes import bp as auth_bp
    from .documents.routes import bp as documents_bp

    app.register_blueprint(auth_bp)
    app.register_blueprint(documents_bp)

    _register_health(app)
    _register_template_helpers(app)
    _register_error_handlers(app)
    _register_security_headers(app)
    _register_cli(app)
    return app


def _register_health(app: Flask) -> None:
    @app.get("/health")
    @limiter.exempt
    def health():
        try:
            db.session.execute(text("SELECT 1"))
            return jsonify(status="ok", database="ok"), 200
        except Exception:  # noqa: BLE001 - health checks must never raise
            app.logger.exception("Health check: database unreachable")
            return jsonify(status="degraded", database="unreachable"), 503


def _register_template_helpers(app: Flask) -> None:
    from .services.audit import ACTION_LABELS
    from .services.files import file_category, file_label, human_size

    try:
        display_tz = ZoneInfo(app.config.get("DISPLAY_TIMEZONE", "UTC"))
    except ZoneInfoNotFoundError:
        display_tz = ZoneInfo("UTC")

    def localtime(value: datetime | None, fmt: str = "%d %b %Y, %H:%M") -> str:
        if value is None:
            return "—"
        if value.tzinfo is None:  # SQLite returns naive datetimes (always UTC here)
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(display_tz).strftime(fmt)

    app.jinja_env.filters["filesize"] = human_size
    app.jinja_env.filters["localtime"] = localtime
    app.jinja_env.filters["file_label"] = file_label
    app.jinja_env.filters["file_category"] = file_category

    @app.context_processor
    def inject_globals():
        data = {
            "app_name": app.config.get("APP_NAME", "DocVault"),
            "action_labels": ACTION_LABELS,
            "max_upload_mb": app.config.get("MAX_UPLOAD_MB", 25),
            "tz_name": str(display_tz),
        }
        if current_user.is_authenticated:
            from .documents.routes import _storage_used

            used = _storage_used(current_user.id)
            quota = app.config.get("USER_QUOTA_MB", 500) * 1024 * 1024
            data["storage"] = {
                "used": used,
                "quota": quota,
                "percent": min(100, round(used * 100 / quota, 1)) if quota else 0,
            }
        return data


def _register_error_handlers(app: Flask) -> None:
    messages = {
        400: ("Bad request", "The request couldn't be understood."),
        403: ("Not allowed", "You don't have permission to do that."),
        404: ("Not found", "That page or document doesn't exist, or it isn't yours."),
        405: ("Not allowed", "That action isn't supported here."),
        429: ("Slow down", "Too many attempts. Please wait a minute and try again."),
        500: ("Something went wrong", "An unexpected error occurred. Please try again."),
    }

    def render_error(code: int, message: str | None = None):
        title, default = messages.get(code, messages[500])
        return render_template("errors/error.html", code=code, title=title, message=message or default), code

    @app.errorhandler(CSRFError)
    def csrf_error(err):
        return render_error(400, "Your form expired or was tampered with. Go back, refresh and try again.")

    @app.errorhandler(413)
    def too_large(err):
        flash(f"Files can be at most {app.config['MAX_UPLOAD_MB']} MB.", "error")
        back = urlsplit(request.referrer or "")
        same_site = back.netloc == request.host and back.path.startswith("/")
        return redirect(f"{back.path}?{back.query}" if same_site and back.query else (back.path if same_site else "/"))

    @app.errorhandler(HTTPException)
    def http_error(err: HTTPException):
        return render_error(err.code or 500)

    @app.errorhandler(Exception)
    def unhandled(err):
        if isinstance(err, HTTPException):
            return render_error(err.code or 500)
        app.logger.exception("Unhandled error")
        db.session.rollback()
        return render_error(500)


def _register_security_headers(app: Flask) -> None:
    @app.after_request
    def set_headers(response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        response.headers.setdefault("Content-Security-Policy", CSP)
        if request.is_secure:
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
        if not request.path.startswith("/static/") and current_user.is_authenticated:
            response.headers["Cache-Control"] = "no-store"
        return response


def _register_cli(app: Flask) -> None:
    @app.cli.command("init-db")
    def init_db():
        """Create all tables (safe to run more than once)."""
        from . import models  # noqa: F401 - register models

        db.create_all()
        click.secho("Database tables are ready.", fg="green")

    @app.cli.command("check-db")
    def check_db():
        """Print the PostgreSQL server version and whether the connection uses TLS."""
        version = db.session.execute(text("SELECT version()")).scalar()
        click.echo(f"Connected: {version}")
        if db.engine.dialect.name == "postgresql":
            ssl = db.session.execute(
                text("SELECT ssl, version FROM pg_stat_ssl WHERE pid = pg_backend_pid()")
            ).first()
            click.echo(f"TLS in use: {bool(ssl and ssl[0])} ({ssl[1] if ssl else 'n/a'})")

    @app.cli.command("check-aws")
    def check_aws():
        """Upload, read back and delete a test object using S3 + KMS."""
        from .services.storage import get_storage

        result = get_storage().self_test()
        for key, value in result.items():
            click.echo(f"{key:>24}: {value}")
        ok = result["round_trip_ok"] and result["server_side_encryption"] == "aws:kms"
        click.secho("S3 + KMS look good." if ok else "Something is off - see above.", fg="green" if ok else "red")
