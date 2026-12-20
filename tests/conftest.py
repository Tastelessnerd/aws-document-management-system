"""Test fixtures: S3 and KMS are emulated in-process by moto.

The database is a temporary SQLite file by default. Set TEST_DATABASE_URL to run
the same suite against PostgreSQL (CI does this with a postgres service container):
    TEST_DATABASE_URL=postgresql+psycopg2://user:pass@localhost:5432/dms_test pytest
"""

import io
import os

import boto3
import pytest
from moto import mock_aws

from app import create_app
from app.extensions import db, limiter

REGION = "ap-south-1"
BUCKET = "test-docvault-bucket"
PDF = b"%PDF-1.7\n% test document\n"


@pytest.fixture
def aws(monkeypatch):
    for name, value in {
        "AWS_ACCESS_KEY_ID": "testing",
        "AWS_SECRET_ACCESS_KEY": "testing",
        "AWS_SESSION_TOKEN": "testing",
        "AWS_DEFAULT_REGION": REGION,
    }.items():
        monkeypatch.setenv(name, value)
    with mock_aws():
        kms = boto3.client("kms", region_name=REGION)
        key_arn = kms.create_key(Description="docvault-test")["KeyMetadata"]["Arn"]
        s3 = boto3.client("s3", region_name=REGION)
        s3.create_bucket(Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": REGION})
        yield {"s3": s3, "key_arn": key_arn}


def make_app(aws, tmp_path, monkeypatch, **overrides):
    monkeypatch.setenv("SECRET_KEY", "test-secret-key")
    monkeypatch.delenv("DB_HOST", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    config = {
        "TESTING": True,
        "SQLALCHEMY_DATABASE_URI": os.getenv("TEST_DATABASE_URL")
        or f"sqlite:///{tmp_path / 'test.db'}",
        "WTF_CSRF_ENABLED": False,
        "RATELIMIT_ENABLED": False,
        "S3_BUCKET": BUCKET,
        "KMS_KEY_ARN": aws["key_arn"],
        "AWS_REGION": REGION,
        "S3_ENDPOINT_URL": None,
    }
    config.update(overrides)
    application = create_app(config)
    with application.app_context():
        db.drop_all()  # start clean even when a shared PostgreSQL database is used
        db.create_all()
        if application.config["RATELIMIT_ENABLED"]:
            limiter.reset()  # the limiter is a module-level singleton shared across test apps
    return application


@pytest.fixture
def app(aws, tmp_path, monkeypatch):
    application = make_app(aws, tmp_path, monkeypatch)
    yield application
    with application.app_context():
        db.session.remove()
        db.drop_all()


@pytest.fixture
def client(app):
    return app.test_client()


@pytest.fixture
def second_client(app):
    return app.test_client()


def register(client, email="alice@example.com", password="Passw0rd!", name="Alice Example"):
    return client.post(
        "/register",
        data={"full_name": name, "email": email, "password": password, "confirm": password},
        follow_redirects=True,
    )


def login(client, email="alice@example.com", password="Passw0rd!"):
    return client.post("/login", data={"email": email, "password": password}, follow_redirects=True)


def upload(client, filename="report.pdf", content=PDF, folder_id="", tags="", description=""):
    return client.post(
        "/upload",
        data={
            "file": (io.BytesIO(content), filename),
            "folder_id": folder_id,
            "tags": tags,
            "description": description,
        },
        content_type="multipart/form-data",
        follow_redirects=True,
    )
