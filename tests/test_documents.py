from urllib.parse import parse_qs, urlsplit

import pytest
from botocore.exceptions import ClientError
from sqlalchemy import select

from app.extensions import db
from app.models import AuditLog, Document, Folder
from tests.conftest import BUCKET, PDF, make_app, register, upload


def _only_doc(app):
    with app.app_context():
        return db.session.scalars(select(Document)).one()


def _folder(app, name):
    with app.app_context():
        return db.session.scalar(select(Folder).where(Folder.name == name))


# ---------------------------------------------------------------- upload & encryption
def test_upload_is_encrypted_with_our_kms_key(client, app, aws):
    register(client)
    response = upload(client, filename="Q3 Report.pdf", tags="Finance, q3, finance")
    assert b"encrypted with AWS KMS" in response.data

    doc = _only_doc(app)
    assert doc.filename == "Q3 Report.pdf"
    assert doc.tags == "finance, q3"
    assert doc.size_bytes == len(PDF)
    assert doc.s3_key.startswith(f"users/{doc.user_id}/") and doc.s3_key.endswith(".pdf")
    assert "Q3" not in doc.s3_key  # user input never becomes part of the S3 key

    head = aws["s3"].head_object(Bucket=BUCKET, Key=doc.s3_key)
    assert head["ServerSideEncryption"] == "aws:kms"
    assert aws["key_arn"].split("/")[-1] in head["SSEKMSKeyId"]
    assert head["Metadata"]["owner-id"] == str(doc.user_id)
    assert head["Metadata"]["sha256"] == doc.sha256
    assert head["ContentType"] == "application/pdf"


@pytest.mark.parametrize("name", ["malware.exe", "page.html", "script.js", "noextension"])
def test_disallowed_types_are_rejected(client, app, name):
    register(client)
    response = upload(client, filename=name, content=b"hello")
    assert b"isn&#39;t allowed" in response.data
    with app.app_context():
        assert db.session.scalar(select(Document)) is None


def test_content_must_match_extension(client, app):
    register(client)
    response = upload(client, filename="invoice.pdf", content=b"MZ\x90\x00 definitely not a pdf")
    assert b"don&#39;t look like a .pdf" in response.data
    with app.app_context():
        assert db.session.scalar(select(Document)) is None


def test_empty_file_rejected(client):
    register(client)
    assert b"empty" in upload(client, content=b"").data


def test_quota_is_enforced(aws, tmp_path, monkeypatch):
    app = make_app(aws, tmp_path, monkeypatch, USER_QUOTA_MB=1)
    client = app.test_client()
    register(client)
    big = b"%PDF-" + b"0" * 600_000
    assert b"encrypted with AWS KMS" in upload(client, filename="a.pdf", content=big).data
    assert b"exceed your storage quota" in upload(client, filename="b.pdf", content=big).data


def test_storage_failure_leaves_no_metadata(client, app, monkeypatch):
    register(client)
    from app.services import storage as storage_module

    def boom(*args, **kwargs):
        raise ClientError({"Error": {"Code": "AccessDenied", "Message": "nope"}}, "PutObject")

    with app.app_context():
        monkeypatch.setattr(storage_module.get_storage(), "upload", boom)
    response = upload(client)
    assert b"Upload failed" in response.data
    with app.app_context():
        assert db.session.scalar(select(Document)) is None


# ---------------------------------------------------------------- download
def test_download_redirects_to_short_lived_presigned_url(client, app):
    register(client)
    upload(client, filename="Résumé 2026.pdf")
    doc = _only_doc(app)

    response = client.get(f"/documents/{doc.id}/download")
    assert response.status_code == 302
    assert response.headers["Cache-Control"] == "no-store"
    location = urlsplit(response.headers["Location"])
    params = parse_qs(location.query)
    assert location.hostname == f"{BUCKET}.s3.ap-south-1.amazonaws.com"
    assert params["X-Amz-Algorithm"] == ["AWS4-HMAC-SHA256"]
    assert params["X-Amz-Expires"] == ["60"]
    assert params["response-content-disposition"][0].startswith("attachment;")
    assert "filename*=UTF-8''R%C3%A9sum%C3%A9%202026.pdf" in params["response-content-disposition"][0]


def test_preview_is_inline_only_for_safe_types(client, app):
    register(client)
    upload(client, filename="notes.pdf")
    upload(client, filename="data.csv", content=b"a,b\n1,2\n")
    with app.app_context():
        pdf = db.session.scalar(select(Document).where(Document.extension == "pdf"))
        csv = db.session.scalar(select(Document).where(Document.extension == "csv"))

    pdf_loc = client.get(f"/documents/{pdf.id}/download?inline=1").headers["Location"]
    csv_loc = client.get(f"/documents/{csv.id}/download?inline=1").headers["Location"]
    assert parse_qs(urlsplit(pdf_loc).query)["response-content-disposition"][0].startswith("inline;")
    assert parse_qs(urlsplit(csv_loc).query)["response-content-disposition"][0].startswith("attachment;")


# ---------------------------------------------------------------- access control
def test_users_cannot_touch_each_others_documents(client, second_client, app, aws):
    register(client)
    upload(client)
    doc = _only_doc(app)

    register(second_client, email="bob@example.com", name="Bob")
    assert second_client.get(f"/documents/{doc.id}").status_code == 404
    assert second_client.get(f"/documents/{doc.id}/download").status_code == 404
    assert second_client.post(f"/documents/{doc.id}/edit", data={"filename": "pwned"}).status_code == 404
    assert second_client.post(f"/documents/{doc.id}/delete").status_code == 404
    assert b"report.pdf" not in second_client.get("/").data
    assert b"report.pdf" not in second_client.get("/search?q=report").data

    # Alice's document is untouched in both RDS and S3.
    assert _only_doc(app).filename == "report.pdf"
    aws["s3"].head_object(Bucket=BUCKET, Key=doc.s3_key)


def test_users_cannot_use_each_others_folders(client, second_client, app):
    register(client)
    client.post("/folders", data={"name": "Private"})
    folder = _folder(app, "Private")

    register(second_client, email="bob@example.com", name="Bob")
    assert second_client.get(f"/?folder={folder.id}").status_code == 404
    assert upload(second_client, folder_id=str(folder.id)).status_code == 404
    assert second_client.post(f"/folders/{folder.id}/delete").status_code == 404
    assert second_client.post("/folders", data={"name": "x", "parent_id": folder.id}).status_code == 404


# ---------------------------------------------------------------- organise
def test_folder_lifecycle_and_moving_documents(client, app):
    register(client)
    client.post("/folders", data={"name": "Work"})
    assert b"already exists" in client.post("/folders", data={"name": "work"}, follow_redirects=True).data
    work = _folder(app, "Work")

    client.post("/folders", data={"name": "Invoices", "parent_id": work.id})
    invoices = _folder(app, "Invoices")
    assert invoices.parent_id == work.id

    upload(client, filename="inv-001.pdf", folder_id=str(invoices.id))
    doc = _only_doc(app)
    assert doc.folder_id == invoices.id

    page = client.get(f"/?folder={invoices.id}").data
    assert b"inv-001.pdf" in page and b"Work" in page  # breadcrumb

    # Non-empty folders can't be deleted.
    response = client.post(f"/folders/{invoices.id}/delete", follow_redirects=True)
    assert b"Only empty folders" in response.data

    # Move to Home, rename and re-tag in one edit.
    client.post(
        f"/documents/{doc.id}/edit",
        data={"filename": "January invoice", "folder_id": "", "tags": "Tax, tax, 2026", "description": "Paid"},
    )
    doc = _only_doc(app)
    assert doc.folder_id is None
    assert doc.filename == "January invoice.pdf"  # extension is preserved
    assert doc.tags == "tax, 2026"

    client.post(f"/folders/{invoices.id}/rename", data={"name": "Bills"})
    assert _folder(app, "Bills") is not None
    assert b"Folder deleted" in client.post(f"/folders/{invoices.id}/delete", follow_redirects=True).data


# ---------------------------------------------------------------- search
def test_search_by_name_tag_description_and_type(client, app):
    register(client)
    upload(client, filename="lease-agreement.pdf", tags="legal, home")
    upload(client, filename="budget.csv", content=b"item,cost\nrent,100\n", description="Monthly household budget")
    upload(client, filename="100%_done.txt", content=b"done")

    def results(query):
        return client.get(f"/search?{query}").data

    assert b"lease-agreement.pdf" in results("q=lease")
    assert b"lease-agreement.pdf" in results("q=LEGAL")
    assert b"budget.csv" in results("q=household")
    assert b"budget.csv" not in results("q=lease")
    assert b"budget.csv" in results("type=sheet")
    assert b"lease-agreement.pdf" not in results("type=sheet")
    # Multiple words must all match.
    assert b"lease-agreement.pdf" not in results("q=lease+budget")
    # LIKE wildcards are treated literally.
    wildcard = results("q=%25")
    assert b"100%_done.txt" in wildcard and b"budget.csv" not in wildcard


# ---------------------------------------------------------------- delete & audit
def test_delete_removes_object_and_metadata(client, app, aws):
    register(client)
    upload(client)
    doc = _only_doc(app)

    response = client.post(f"/documents/{doc.id}/delete", follow_redirects=True)
    assert b"Deleted" in response.data
    with app.app_context():
        assert db.session.scalar(select(Document)) is None
        actions = db.session.scalars(select(AuditLog.action)).all()
    assert {"register", "upload", "delete"} <= set(actions)
    with pytest.raises(ClientError):
        aws["s3"].head_object(Bucket=BUCKET, Key=doc.s3_key)


def test_activity_page_shows_audit_trail(client, app):
    register(client)
    upload(client)
    doc = _only_doc(app)
    client.get(f"/documents/{doc.id}/download")
    page = client.get("/activity").data
    assert b"Uploaded" in page and b"Downloaded" in page and b"Created account" in page


def test_detail_page_renders(client, app):
    register(client)
    upload(client, filename="photo.png", content=b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
    doc = _only_doc(app)
    page = client.get(f"/documents/{doc.id}").data
    assert b"SSE-KMS" in page and b"Preview" in page and doc.sha256.encode() in page


def test_check_aws_cli(app):
    result = app.test_cli_runner().invoke(args=["check-aws"])
    assert result.exit_code == 0, result.output
    assert "aws:kms" in result.output
    assert "S3 + KMS look good" in result.output
