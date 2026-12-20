from sqlalchemy import select

from app.extensions import db
from app.models import AuditLog, User
from tests.conftest import login, make_app, register


def test_register_logs_user_in(client, app):
    response = register(client)
    assert response.status_code == 200
    assert b"Your account is ready" in response.data
    with app.app_context():
        user = db.session.scalar(select(User).where(User.email == "alice@example.com"))
        assert user is not None
        assert user.password_hash != "Passw0rd!"
        assert user.password_hash.startswith("scrypt:")


def test_email_is_case_insensitive_and_unique(client):
    register(client, email="Alice@Example.com")
    client.post("/logout")
    response = register(client, email="alice@example.com")
    assert b"already exists" in response.data


def test_weak_password_rejected(client):
    response = register(client, password="password")
    assert b"at least one letter and one number" in response.data


def test_login_logout_flow(client):
    register(client)
    client.post("/logout")
    assert client.get("/").status_code == 302  # back to login

    response = login(client)
    assert b"My documents" in response.data

    response = client.post("/logout", follow_redirects=True)
    assert b"signed out" in response.data


def test_wrong_password_is_generic_and_audited(client, app):
    register(client)
    client.post("/logout")
    response = login(client, password="WrongPass1")
    assert b"Incorrect email or password" in response.data
    unknown = login(client, email="nobody@example.com", password="WrongPass1")
    assert b"Incorrect email or password" in unknown.data
    with app.app_context():
        actions = db.session.scalars(select(AuditLog.action)).all()
        assert "login_failed" in actions


def test_pages_require_login(client):
    for path in ["/", "/search", "/activity"]:
        response = client.get(path)
        assert response.status_code == 302
        assert "/login" in response.headers["Location"]


def test_open_redirect_is_blocked(client):
    register(client)
    client.post("/logout")
    response = client.post(
        "/login?next=//evil.example.com/phish",
        data={"email": "alice@example.com", "password": "Passw0rd!"},
    )
    assert response.status_code == 302
    assert "evil.example.com" not in response.headers["Location"]


def test_login_rate_limit(aws, tmp_path, monkeypatch):
    app = make_app(aws, tmp_path, monkeypatch, RATELIMIT_ENABLED=True, LOGIN_RATE_LIMIT="3 per minute")
    client = app.test_client()
    codes = [
        client.post("/login", data={"email": "x@example.com", "password": "nope1234"}).status_code
        for _ in range(4)
    ]
    assert codes[:3] == [200, 200, 200]
    assert codes[3] == 429


def test_security_headers(client):
    response = client.get("/login")
    assert response.headers["X-Frame-Options"] == "DENY"
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert "default-src 'self'" in response.headers["Content-Security-Policy"]


def test_health(client):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.get_json() == {"status": "ok", "database": "ok"}
