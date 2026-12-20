"""Document & folder management: browse, upload, download, organise, search, delete.

Access control rule: every query is scoped with ``user_id == current_user.id``.
A document or folder that belongs to someone else returns 404 (not 403), so the
app never even confirms that another user's resource exists.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone

from botocore.exceptions import BotoCoreError, ClientError
from flask import (
    Blueprint,
    abort,
    current_app,
    flash,
    redirect,
    render_template,
    request,
    url_for,
)
from flask_login import current_user, login_required
from sqlalchemy import func, or_, select
from sqlalchemy.exc import SQLAlchemyError

from ..extensions import db
from ..forms import UploadForm
from ..models import AuditLog, Document, Folder
from ..services import audit
from ..services.files import (
    CATEGORIES,
    FILE_TYPES,
    PREVIEWABLE,
    clean_filename,
    clean_folder_name,
    content_matches_extension,
    content_type_for,
    extensions_for,
    get_extension,
    hash_and_measure,
    human_size,
    normalize_tags,
)
from ..services.storage import DocumentStorage, StorageNotConfigured, get_storage
from ..utils import escape_like, parse_int

log = logging.getLogger(__name__)
bp = Blueprint("documents", __name__)

PER_PAGE = 20
MAX_FOLDER_DEPTH = 5
SORTS = {
    "updated": (Document.updated_at.desc(),),
    "oldest": (Document.created_at.asc(),),
    "name": (func.lower(Document.filename).asc(),),
    "size": (Document.size_bytes.desc(),),
}
STORAGE_ERRORS = (BotoCoreError, ClientError, StorageNotConfigured)


# --------------------------------------------------------------------------- helpers
def _owned_document_or_404(doc_id: uuid.UUID) -> Document:
    doc = db.session.scalar(
        select(Document).where(Document.id == doc_id, Document.user_id == current_user.id)
    )
    if doc is None:
        abort(404)
    return doc


def _owned_folder_or_404(folder_id: int) -> Folder:
    folder = db.session.scalar(
        select(Folder).where(Folder.id == folder_id, Folder.user_id == current_user.id)
    )
    if folder is None:
        abort(404)
    return folder


def _folder_from_value(value) -> Folder | None:
    """'' / None -> root (None). A valid id must belong to the current user."""
    if value in (None, ""):
        return None
    folder_id = parse_int(value)
    if folder_id is None:
        abort(400)
    return _owned_folder_or_404(folder_id)


def _folder_choices() -> list[tuple[int, str]]:
    folders = db.session.scalars(select(Folder).where(Folder.user_id == current_user.id)).all()
    return sorted(((f.id, f.path) for f in folders), key=lambda item: item[1].lower())


def _storage_used(user_id: int) -> int:
    return db.session.scalar(
        select(func.coalesce(func.sum(Document.size_bytes), 0)).where(Document.user_id == user_id)
    )


def _index_url(folder_id: int | None) -> str:
    return url_for("documents.index", folder=folder_id) if folder_id else url_for("documents.index")


# --------------------------------------------------------------------------- browse
@bp.route("/")
@login_required
def index():
    folder = _folder_from_value(request.args.get("folder"))
    sort = request.args.get("sort", "updated")
    if sort not in SORTS:
        sort = "updated"
    page = max(parse_int(request.args.get("page")) or 1, 1)

    parent_filter = Folder.parent_id == folder.id if folder else Folder.parent_id.is_(None)
    subfolders = db.session.scalars(
        select(Folder)
        .where(Folder.user_id == current_user.id, parent_filter)
        .order_by(func.lower(Folder.name))
    ).all()

    counts = {}
    if subfolders:
        rows = db.session.execute(
            select(Document.folder_id, func.count())
            .where(
                Document.user_id == current_user.id,
                Document.folder_id.in_([f.id for f in subfolders]),
            )
            .group_by(Document.folder_id)
        ).all()
        counts = {folder_id: n for folder_id, n in rows}

    doc_filter = Document.folder_id == folder.id if folder else Document.folder_id.is_(None)
    pagination = db.paginate(
        select(Document)
        .where(Document.user_id == current_user.id, doc_filter)
        .order_by(*SORTS[sort]),
        page=page,
        per_page=PER_PAGE,
        error_out=False,
    )

    upload_form = UploadForm(folder_id=str(folder.id) if folder else "")
    return render_template(
        "documents/index.html",
        folder=folder,
        breadcrumb=(folder.ancestors() + [folder]) if folder else [],
        subfolders=subfolders,
        folder_counts=counts,
        pagination=pagination,
        sort=sort,
        upload_form=upload_form,
        accept=",".join(f".{ext}" for ext in FILE_TYPES),
        can_nest=(folder.depth + 1 < MAX_FOLDER_DEPTH) if folder else True,
    )


# --------------------------------------------------------------------------- upload
@bp.route("/upload", methods=["POST"])
@login_required
def upload():
    form = UploadForm()
    folder = _folder_from_value(form.folder_id.data)
    back = _index_url(folder.id if folder else None)

    if not form.validate_on_submit():
        for errors in form.errors.values():
            flash(errors[0], "error")
        return redirect(back)

    file = form.file.data
    filename = clean_filename(file.filename)
    extension = get_extension(filename)
    if not filename or extension not in FILE_TYPES:
        allowed = ", ".join(sorted(FILE_TYPES))
        flash(f"That file type isn't allowed. Allowed types: {allowed}.", "error")
        return redirect(back)

    size, sha256, head = hash_and_measure(file.stream)
    max_bytes = current_app.config["MAX_UPLOAD_MB"] * 1024 * 1024
    quota = current_app.config["USER_QUOTA_MB"] * 1024 * 1024
    if size == 0:
        flash("That file is empty.", "error")
        return redirect(back)
    if size > max_bytes:
        flash(f"Files can be at most {current_app.config['MAX_UPLOAD_MB']} MB.", "error")
        return redirect(back)
    if _storage_used(current_user.id) + size > quota:
        flash("Uploading this file would exceed your storage quota.", "error")
        return redirect(back)
    if not content_matches_extension(extension, head):
        flash(f"The file contents don't look like a .{extension} file.", "error")
        return redirect(back)

    doc_id = uuid.uuid4()
    s3_key = DocumentStorage.build_key(current_user.id, doc_id, extension)
    content_type = content_type_for(extension)

    try:
        storage = get_storage()
        storage.upload(file.stream, s3_key, content_type, current_user.id, sha256)
    except STORAGE_ERRORS:
        log.exception("S3 upload failed for user %s", current_user.id)
        flash("Upload failed: the storage service is unavailable. Please try again.", "error")
        return redirect(back)

    db.session.add(
        Document(
            id=doc_id,
            user_id=current_user.id,
            folder_id=folder.id if folder else None,
            filename=filename,
            extension=extension,
            content_type=content_type,
            size_bytes=size,
            sha256=sha256,
            s3_key=s3_key,
            description=(form.description.data or "").strip(),
            tags=normalize_tags(form.tags.data),
        )
    )
    audit.record("upload", document_id=doc_id, detail=filename)
    try:
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        log.exception("Saving metadata failed; removing orphaned S3 object %s", s3_key)
        try:
            storage.delete(s3_key)  # compensating action keeps S3 and RDS consistent
        except STORAGE_ERRORS:
            log.exception("Could not remove orphaned object %s", s3_key)
        flash("Upload failed while saving the document details. Please try again.", "error")
        return redirect(back)

    flash(f"Uploaded “{filename}” ({human_size(size)}) — encrypted with AWS KMS.", "success")
    return redirect(back)


# --------------------------------------------------------------------------- view / download
@bp.route("/documents/<uuid:doc_id>")
@login_required
def detail(doc_id):
    doc = _owned_document_or_404(doc_id)
    history = db.session.scalars(
        select(AuditLog)
        .where(AuditLog.user_id == current_user.id, AuditLog.document_id == doc.id)
        .order_by(AuditLog.created_at.desc())
        .limit(10)
    ).all()
    return render_template(
        "documents/detail.html",
        doc=doc,
        folder_choices=_folder_choices(),
        previewable=doc.extension in PREVIEWABLE,
        history=history,
    )


@bp.route("/documents/<uuid:doc_id>/download")
@login_required
def download(doc_id):
    doc = _owned_document_or_404(doc_id)  # ownership check BEFORE any URL is signed
    inline = request.args.get("inline") == "1" and doc.extension in PREVIEWABLE
    try:
        url = get_storage().presigned_download_url(
            doc.s3_key, doc.filename, doc.content_type, inline=inline
        )
    except STORAGE_ERRORS:
        log.exception("Could not sign download URL for %s", doc.id)
        flash("Download is temporarily unavailable. Please try again.", "error")
        return redirect(url_for("documents.detail", doc_id=doc.id))

    audit.record("preview" if inline else "download", document_id=doc.id, detail=doc.filename)
    db.session.commit()

    response = redirect(url, code=302)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


# --------------------------------------------------------------------------- organise
@bp.route("/documents/<uuid:doc_id>/edit", methods=["POST"])
@login_required
def edit(doc_id):
    doc = _owned_document_or_404(doc_id)

    new_name = clean_filename(request.form.get("filename"))
    if not new_name:
        flash("The file name can't be empty.", "error")
        return redirect(url_for("documents.detail", doc_id=doc.id))
    if get_extension(new_name) != doc.extension:
        new_name = f"{new_name}.{doc.extension}"  # the extension is fixed by the stored content

    new_folder = _folder_from_value(request.form.get("folder_id"))
    new_folder_id = new_folder.id if new_folder else None
    new_description = (request.form.get("description") or "").strip()[:1000]
    new_tags = normalize_tags(request.form.get("tags"))

    changes = []
    if new_name != doc.filename:
        changes.append(f"renamed to “{new_name}”")
        doc.filename = new_name
    if new_folder_id != doc.folder_id:
        changes.append(f"moved to {new_folder.path if new_folder else 'Home'}")
        doc.folder_id = new_folder_id
    if new_description != (doc.description or ""):
        changes.append("description updated")
        doc.description = new_description
    if new_tags != (doc.tags or ""):
        changes.append("tags updated")
        doc.tags = new_tags

    if changes:
        audit.record("update", document_id=doc.id, detail="; ".join(changes))
        db.session.commit()
        flash("Changes saved.", "success")
    else:
        flash("Nothing to change.", "info")
    return redirect(url_for("documents.detail", doc_id=doc.id))


@bp.route("/documents/<uuid:doc_id>/delete", methods=["POST"])
@login_required
def delete(doc_id):
    doc = _owned_document_or_404(doc_id)
    folder_id = doc.folder_id
    try:
        get_storage().delete(doc.s3_key)
    except STORAGE_ERRORS:
        log.exception("S3 delete failed for %s", doc.id)
        flash("Couldn't delete the file from storage. Please try again.", "error")
        return redirect(url_for("documents.detail", doc_id=doc.id))

    audit.record("delete", document_id=doc.id, detail=doc.filename)
    name = doc.filename
    db.session.delete(doc)
    db.session.commit()
    flash(f"Deleted “{name}”.", "success")
    return redirect(_index_url(folder_id))


@bp.route("/folders", methods=["POST"])
@login_required
def create_folder():
    parent = _folder_from_value(request.form.get("parent_id"))
    back = _index_url(parent.id if parent else None)
    name = clean_folder_name(request.form.get("name"))
    if not name:
        flash("Give the folder a name.", "error")
        return redirect(back)
    if parent and parent.depth + 1 >= MAX_FOLDER_DEPTH:
        flash(f"Folders can be nested at most {MAX_FOLDER_DEPTH} levels deep.", "error")
        return redirect(back)

    parent_filter = Folder.parent_id == parent.id if parent else Folder.parent_id.is_(None)
    duplicate = db.session.scalar(
        select(Folder).where(
            Folder.user_id == current_user.id,
            parent_filter,
            func.lower(Folder.name) == name.lower(),
        )
    )
    if duplicate:
        flash(f"A folder called “{name}” already exists here.", "error")
        return redirect(back)

    folder = Folder(user_id=current_user.id, parent_id=parent.id if parent else None, name=name)
    db.session.add(folder)
    audit.record("folder_create", detail=name)
    db.session.commit()
    flash(f"Created folder “{name}”.", "success")
    return redirect(back)


@bp.route("/folders/<int:folder_id>/rename", methods=["POST"])
@login_required
def rename_folder(folder_id):
    folder = _owned_folder_or_404(folder_id)
    name = clean_folder_name(request.form.get("name"))
    if not name:
        flash("Give the folder a name.", "error")
        return redirect(_index_url(folder.id))

    parent_filter = (
        Folder.parent_id == folder.parent_id if folder.parent_id else Folder.parent_id.is_(None)
    )
    duplicate = db.session.scalar(
        select(Folder).where(
            Folder.user_id == current_user.id,
            parent_filter,
            Folder.id != folder.id,
            func.lower(Folder.name) == name.lower(),
        )
    )
    if duplicate:
        flash(f"A folder called “{name}” already exists here.", "error")
        return redirect(_index_url(folder.id))

    old = folder.name
    folder.name = name
    audit.record("folder_rename", detail=f"{old} → {name}")
    db.session.commit()
    flash("Folder renamed.", "success")
    return redirect(_index_url(folder.id))


@bp.route("/folders/<int:folder_id>/delete", methods=["POST"])
@login_required
def delete_folder(folder_id):
    folder = _owned_folder_or_404(folder_id)
    has_docs = db.session.scalar(select(func.count()).where(Document.folder_id == folder.id))
    has_children = db.session.scalar(select(func.count()).where(Folder.parent_id == folder.id))
    if has_docs or has_children:
        flash("Only empty folders can be deleted. Move or delete what's inside first.", "error")
        return redirect(_index_url(folder.id))

    parent_id = folder.parent_id
    audit.record("folder_delete", detail=folder.path)
    db.session.delete(folder)
    db.session.commit()
    flash("Folder deleted.", "success")
    return redirect(_index_url(parent_id))


# --------------------------------------------------------------------------- search
def _parse_date(value: str | None) -> datetime | None:
    try:
        return datetime.strptime(value or "", "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


@bp.route("/search")
@login_required
def search():
    q = (request.args.get("q") or "").strip()[:200]
    category = request.args.get("type", "")
    folder_value = request.args.get("folder", "")
    date_from = _parse_date(request.args.get("from"))
    date_to = _parse_date(request.args.get("to"))
    page = max(parse_int(request.args.get("page")) or 1, 1)

    stmt = select(Document).where(Document.user_id == current_user.id)

    # Every word must match the name, description or tags (case-insensitive).
    for term in q.split()[:8]:
        pattern = f"%{escape_like(term)}%"
        stmt = stmt.where(
            or_(
                Document.filename.ilike(pattern, escape="\\"),
                Document.description.ilike(pattern, escape="\\"),
                Document.tags.ilike(pattern, escape="\\"),
            )
        )
    if category in CATEGORIES:
        stmt = stmt.where(Document.extension.in_(extensions_for(category)))
    if folder_value == "root":
        stmt = stmt.where(Document.folder_id.is_(None))
    elif folder_value:
        stmt = stmt.where(Document.folder_id == _folder_from_value(folder_value).id)
    if date_from:
        stmt = stmt.where(Document.created_at >= date_from)
    if date_to:
        stmt = stmt.where(Document.created_at < date_to + timedelta(days=1))

    searched = bool(q or category in CATEGORIES or folder_value or date_from or date_to)
    pagination = None
    if searched:
        pagination = db.paginate(
            stmt.order_by(Document.updated_at.desc()),
            page=page,
            per_page=PER_PAGE,
            error_out=False,
        )

    return render_template(
        "documents/search.html",
        q=q,
        category=category,
        folder_value=folder_value,
        date_from=request.args.get("from", ""),
        date_to=request.args.get("to", ""),
        categories=CATEGORIES,
        folder_choices=_folder_choices(),
        pagination=pagination,
        searched=searched,
    )


# --------------------------------------------------------------------------- activity
@bp.route("/activity")
@login_required
def activity():
    entries = db.session.scalars(
        select(AuditLog)
        .where(AuditLog.user_id == current_user.id)
        .order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
        .limit(100)
    ).all()
    return render_template("documents/activity.html", entries=entries)
