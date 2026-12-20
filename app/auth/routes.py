"""Registration, login and logout."""

from __future__ import annotations

from flask import Blueprint, current_app, flash, redirect, render_template, request, session, url_for
from flask_login import current_user, login_required, login_user, logout_user
from sqlalchemy import select
from werkzeug.security import check_password_hash, generate_password_hash

from ..extensions import db, limiter
from ..forms import LoginForm, RegisterForm
from ..models import User, utcnow
from ..services import audit
from ..utils import safe_next_url

bp = Blueprint("auth", __name__)

_dummy_hash: str | None = None


def _equalize_timing(password: str) -> None:
    """Hash anyway when the email is unknown so response time doesn't reveal which emails exist."""
    global _dummy_hash
    if _dummy_hash is None:
        _dummy_hash = generate_password_hash("timing-equalizer-password")
    check_password_hash(_dummy_hash, password)


def _login_limit() -> str:
    return current_app.config["LOGIN_RATE_LIMIT"]


@bp.route("/register", methods=["GET", "POST"])
@limiter.limit(_login_limit, methods=["POST"])
def register():
    if current_user.is_authenticated:
        return redirect(url_for("documents.index"))

    form = RegisterForm()
    if form.validate_on_submit():
        email = form.email.data.strip().lower()
        if db.session.scalar(select(User).where(User.email == email)):
            form.email.errors.append("An account with this email already exists.")
        else:
            user = User(email=email, full_name=form.full_name.data.strip())
            user.set_password(form.password.data)
            user.last_login_at = utcnow()
            db.session.add(user)
            db.session.flush()  # assigns user.id
            audit.record("register", user_id=user.id)
            db.session.commit()

            session.clear()
            login_user(user)
            session.permanent = True
            flash("Welcome! Your account is ready. Upload your first document below.", "success")
            return redirect(url_for("documents.index"))

    return render_template("auth/register.html", form=form)


@bp.route("/login", methods=["GET", "POST"])
@limiter.limit(_login_limit, methods=["POST"])
def login():
    if current_user.is_authenticated:
        return redirect(url_for("documents.index"))

    form = LoginForm()
    if form.validate_on_submit():
        email = form.email.data.strip().lower()
        user = db.session.scalar(select(User).where(User.email == email))

        if user is not None and user.check_password(form.password.data):
            next_url = safe_next_url(request.args.get("next"))
            session.clear()  # prevent session fixation
            login_user(user)
            session.permanent = True
            user.last_login_at = utcnow()
            audit.record("login", user_id=user.id)
            db.session.commit()
            return redirect(next_url or url_for("documents.index"))

        if user is None:
            _equalize_timing(form.password.data)
        else:
            audit.record("login_failed", user_id=user.id)
            db.session.commit()
        flash("Incorrect email or password.", "error")

    return render_template("auth/login.html", form=form)


@bp.route("/logout", methods=["POST"])
@login_required
def logout():
    audit.record("logout")
    db.session.commit()
    logout_user()
    session.clear()
    flash("You have been signed out.", "info")
    return redirect(url_for("auth.login"))
