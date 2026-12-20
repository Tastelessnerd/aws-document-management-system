"""Activity log helpers. Entries are added to the current DB session; the caller commits."""

from __future__ import annotations

import uuid

from flask import request
from flask_login import current_user

from ..extensions import db
from ..models import AuditLog

ACTION_LABELS = {
    "register": "Created account",
    "login": "Signed in",
    "login_failed": "Failed sign-in attempt",
    "logout": "Signed out",
    "upload": "Uploaded",
    "download": "Downloaded",
    "preview": "Previewed",
    "update": "Edited",
    "delete": "Deleted",
    "folder_create": "Created folder",
    "folder_rename": "Renamed folder",
    "folder_delete": "Deleted folder",
}


def record(
    action: str,
    *,
    user_id: int | None = None,
    document_id: uuid.UUID | None = None,
    detail: str = "",
) -> None:
    if user_id is None:
        user_id = current_user.id
    db.session.add(
        AuditLog(
            user_id=user_id,
            action=action,
            document_id=document_id,
            detail=(detail or "")[:500],
            ip_address=(request.remote_addr or "")[:45] if request else None,
        )
    )
