"""The page reader on PDFs: text with evidence, and an honest reason when there is none."""

from __future__ import annotations

import asyncio
import io
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from navig.net.ssrf import SsrfPolicy
from navig.tools import adaptive_read as ar
from navig.tools import pdf_text, web

LINE = "The tern migrates 71000 kilometres every year, the longest known journey."


def make_pdf(*pages: str, title: str = "Tern report") -> str:
    """A small ASCII PDF with one line of text per page; an empty string is a page without text."""
    count = len(pages)
    kids = " ".join(f"{4 + 2 * i} 0 R" for i in range(count))
    objects = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        f"<< /Type /Pages /Count {count} /Kids [{kids}] >>",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    for i, text in enumerate(pages):
        stream = f"BT /F1 12 Tf 72 700 Td ({text}) Tj ET" if text else ""
        objects += [
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents {5 + 2 * i} 0 R "
            "/Resources << /Font << /F1 3 0 R >> >> >>",
            f"<< /Length {len(stream)} >>\nstream\n{stream}\nendstream",
        ]
    objects.append(f"<< /Title ({title}) >>")
    out, offsets = "%PDF-1.4\n", []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n{body}\nendobj\n"
    table = "".join(f"{at:010d} 00000 n \n" for at in offsets)
    size = len(objects) + 1
    return (f"{out}xref\n0 {size}\n0000000000 65535 f \n{table}trailer\n<< /Size {size} /Root 1 0 R "
            f"/Info {size - 1} 0 R >>\nstartxref\n{len(out)}\n%%EOF\n")


def serve(monkeypatch, body: str, ctype: str = "application/pdf", **kw) -> ar.ReadResult:
    monkeypatch.setattr(web, "_fetch_cache", {})
    monkeypatch.setattr(ar, "_settings", lambda: {})

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            try:
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body.encode())
            except OSError:
                pass  # the reader hung up at its size cap

        def log_message(self, *_args: object) -> None:
            pass

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        request = ar.ReadRequest(
            f"http://127.0.0.1:{server.server_port}/paper",
            policy=SsrfPolicy(allow_private_network=True), **kw)
        try:
            return asyncio.run(ar.read_page(request))
        finally:
            server.shutdown()


@pytest.mark.parametrize("ctype", ["application/pdf", "application/octet-stream", "text/plain"])
def test_a_pdf_is_read_with_its_evidence(monkeypatch, ctype):
    result = serve(monkeypatch, make_pdf(LINE, f"Second page. {LINE}"), ctype, facts=("71000 kilometres",))
    assert (result.status, result.reason, result.engine) == ("complete", "pdf", "pdf")
    assert LINE in result.content and "Second page." in result.content
    seen = result.observation
    assert seen.title == "Tern report" and "71000" in seen.passage and seen.content_sha256
    assert not result.truncated and not result.missing_facts


def test_a_web_page_that_mentions_the_pdf_header_stays_a_web_page(monkeypatch):
    body = f"<html><title>Format</title><p>A file starts with %PDF-1.4.</p><p>{LINE}</p></html>"
    result = serve(monkeypatch, body, "text/html")
    assert (result.status, result.engine) == ("complete", "httpx")


def test_a_pdf_may_be_larger_than_a_web_page_but_not_endless(monkeypatch):
    body = make_pdf(LINE)
    monkeypatch.setattr(ar, "_MAX_BYTES", 100)
    assert serve(monkeypatch, body).ok
    monkeypatch.setattr(pdf_text, "MAX_BYTES", len(body) - 1)
    result = serve(monkeypatch, body)
    assert (result.status, result.reason, result.content) == ("failed", "oversized", "")


@pytest.mark.parametrize(("pages", "status", "reason"), [
    (["", ""], "failed", "scanned_pdf"),
    ([LINE, "", ""], "partial", "scanned_pages"),
    (["Page 1", "Page 2"], "partial", "scanned_pages"),
    ([LINE, LINE, ""], "complete", "pdf"),
    (["Dummy PDF file"], "complete", "pdf"),
])
def test_pages_without_text_are_reported(pages, status, reason):
    got = pdf_text.read_pdf(make_pdf(*pages).encode(), 60)
    assert (got.status, got.reason, got.pages) == (status, reason, len(pages))


def test_a_password_and_a_broken_file_are_named():
    pypdf = pytest.importorskip("pypdf")
    out = io.BytesIO()
    writer = pypdf.PdfWriter(clone_from=io.BytesIO(make_pdf(LINE).encode()))
    writer.encrypt("secret", algorithm="RC4-128")
    writer.write(out)
    assert pdf_text.read_pdf(out.getvalue(), 60).reason == "pdf_password"
    assert pdf_text.read_pdf(b"%PDF-1.4\nnot really", 60).reason == "pdf_unreadable"


def test_running_out_of_time_keeps_finished_pages(monkeypatch):
    lines = f'{{"pages": 9, "title": "T"}}\n"{LINE}"\n"half a li'.encode()

    def slow(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, kw["timeout"], output=lines)

    monkeypatch.setattr(subprocess, "run", slow)
    got = pdf_text.read_pdf(b"%PDF-", 1)
    assert (got.status, got.reason, got.text) == ("partial", "pdf_cut", LINE)


def test_a_reader_that_hangs_is_killed_in_time(monkeypatch, tmp_path):
    hang = tmp_path / "hang.py"
    hang.write_text("import time; time.sleep(60)", encoding="utf-8")
    monkeypatch.setattr(pdf_text, "__file__", str(hang))
    assert pdf_text.read_pdf(b"%PDF-", 0.5).reason == "timeout"


def test_missing_pdf_support_says_how_to_add_it(monkeypatch, tmp_path):
    (tmp_path / "pypdf.py").write_text("raise ImportError", encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    got = pdf_text.read_pdf(make_pdf(LINE).encode(), 60)
    assert got.reason == "pdf_support_missing"
    assert "pip install pypdf" in ar.ReadResult("failed", got.reason, "u").explain()


def test_text_is_searchable_and_encodable():
    assert pdf_text._clean("\ufb01nding a\ud800b\x00") == "finding a?b"
