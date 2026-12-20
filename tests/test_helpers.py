import pytest

from app.services.files import (
    clean_filename,
    content_matches_extension,
    get_extension,
    human_size,
    normalize_tags,
)
from app.services.storage import content_disposition
from app.utils import escape_like, safe_next_url


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("report.pdf", "report.pdf"),
        ("C:\\Users\\me\\Desktop\\report.pdf", "report.pdf"),
        ("../../etc/passwd.txt", "passwd.txt"),
        ("  my\tfile\n name.docx ", "my file name.docx"),
        ("...hidden.txt", "hidden.txt"),
    ],
)
def test_clean_filename(raw, expected):
    assert clean_filename(raw) == expected


def test_clean_filename_truncates_but_keeps_extension():
    name = clean_filename("a" * 300 + ".pdf")
    assert len(name) <= 200 and name.endswith(".pdf")


def test_get_extension():
    assert get_extension("Archive.TAR.ZIP") == "zip"
    assert get_extension("README") == ""


def test_normalize_tags():
    assert normalize_tags(" Tax, 2026 ,tax,, Receipts ") == "tax, 2026, receipts"
    assert normalize_tags(",".join(str(i) for i in range(20))).count(",") == 9


def test_signatures():
    assert content_matches_extension("pdf", b"%PDF-1.7")
    assert not content_matches_extension("pdf", b"MZ\x90")
    assert content_matches_extension("docx", b"PK\x03\x04rest")
    assert content_matches_extension("webp", b"RIFF\x00\x00\x00\x00WEBPVP8")
    assert content_matches_extension("txt", b"plain text")
    assert not content_matches_extension("txt", b"bin\x00ary")


def test_content_disposition_handles_unicode_and_quotes():
    header = content_disposition('Mé "quote".pdf')
    assert header.startswith('attachment; filename="M quote.pdf"')
    assert "filename*=UTF-8''M%C3%A9%20%22quote%22.pdf" in header
    assert content_disposition("a.pdf", inline=True).startswith("inline;")


@pytest.mark.parametrize(
    "target, expected",
    [
        ("/documents/1", "/documents/1"),
        ("//evil.com", None),
        ("https://evil.com", None),
        ("/\\evil.com", None),
        ("javascript:alert(1)", None),
        ("", None),
    ],
)
def test_safe_next_url(target, expected):
    assert safe_next_url(target) == expected


def test_escape_like():
    assert escape_like("100%_a\\b") == "100\\%\\_a\\\\b"


def test_human_size():
    assert human_size(512) == "512 B"
    assert human_size(2048) == "2.0 KB"
    assert human_size(5 * 1024 * 1024) == "5.0 MB"
