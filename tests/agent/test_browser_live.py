"""The browser tool against a real Chromium and a local website: a goal does the whole
job, stops at « Payer », and presses it once when the operator approved exactly that."""

from __future__ import annotations

import asyncio
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from navig.agent.tools import browser_session as bs
from navig.agent.tools.browser_tools import BrowserTool
from navig.missions import web_actions as wa
from navig.tools import approval as ap

pytest.importorskip("playwright")

PAGE = """<!doctype html><meta charset=utf-8><title>Boutique</title><h1>Commande</h1>
<form method=post action=/paid enctype=multipart/form-data>
<label>Prénom Nom <input name=both></label><label>Nom <input name=nom></label><label>Mot de passe <input type=password name=pw></label>
<label>Taille <select name=taille><option>Petit<option>Grand</select></label>
<label><input type=checkbox name=cgv> Conditions</label>
<label>Justificatif <input type=file name=doc></label>
<p>Total : <span id=t>49,90 €</span></p><button>Payer</button></form>
<a href=/facture.pdf>Facture</a><button type=button onclick="document.title='clicked'">Suivant</button>
<button type=button onclick="document.title='bad'"></button>"""


@pytest.fixture
def site():
    paid: list[bytes] = []

    class Handler(BaseHTTPRequestHandler):
        def _send(self, body: bytes, kind="text/html"):
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            self._send(b"%PDF-1.4 x", "application/pdf") if self.path == "/facture.pdf" else self._send(PAGE.encode())

        def do_POST(self):
            paid.append(self.rfile.read(int(self.headers["Content-Length"])))
            self._send(b"<h1>Merci</h1>")

        def log_message(self, *a):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}", paid
    server.shutdown()
    server.server_close()


@pytest.fixture
def goal(tmp_path, monkeypatch):
    from navig.browser.controller import BrowserConfig, BrowserController

    async def real(stealth=False, cdp_url=None, proxy=None, **kw):
        ctrl = BrowserController(BrowserConfig(headless=True))
        await ctrl.start()
        return ctrl

    monkeypatch.setattr(bs, "_open_controller", real)
    monkeypatch.setattr("navig.net.ssrf.check_url", lambda url, policy=None: None)
    monkeypatch.setattr(wa, "_path", lambda: tmp_path / "approvals" / "web_actions.json")
    monkeypatch.setenv("NAVIG_BOOKMARKS_DB", str(tmp_path / "bookmarks.db"))
    folder = tmp_path / "goal"
    folder.mkdir()
    (folder / "id.txt").write_text("proof", encoding="utf-8")
    bs.close_all()
    yield ap.MissionGrant(mission_id="m", goal_id="g1", web_access=False, workspace=None), folder
    bs.close_all()


def _run(grant, folder, command):
    grant = ap.MissionGrant(mission_id="m", goal_id=grant.goal_id, web_access=True, workspace=str(folder))
    with ap.mission_grant(grant):
        res = asyncio.run(BrowserTool().run({"command": command if isinstance(command, str) else "; ".join(command), "_session_id": "live"}))
    if not res.success and "Executable doesn't exist" in str(res.error):
        pytest.skip("Playwright Chromium is not installed (playwright install chromium)")
    assert res.success, res.error
    return str(res.output["result"])


def _ref(snapshot, role, name):
    match = re.search(rf'@e(\d+) {role} "{name}"', snapshot)
    assert match, snapshot
    return f"@e{match.group(1)}"


def _fill(run, url, name="Alice"):
    run(f"navigate {url}")
    snap = run("snapshot")
    ref = lambda role, label: _ref(snap, role, label)  # noqa: E731
    out = run([
        f"fill {ref('textbox', 'Nom')} {name}", f"fill {ref('textbox', 'Mot de passe')} hunter2secret",
        f"select {ref('combobox', 'Taille')} Grand", f"check {ref('checkbox', 'Conditions')}",
        f"upload {ref('button', 'Justificatif')} id.txt",
    ])
    assert "hunter2secret" not in out and "Alice" not in out
    return snap, out


def test_a_goal_does_everything_but_the_last_click_and_then_that_once(site, goal):
    url, paid = site
    grant, folder = goal
    run = lambda command: _run(grant, folder, command)  # noqa: E731

    snap, out = _fill(run, url)
    assert "selected 'Grand'" in out and "checked" in out and "attached id.txt" in out
    assert "bookmarked" in run("bookmark a shop") and "already" in run("bookmark")
    assert "downloaded facture.pdf" in run(f"download {_ref(snap, 'link', 'Facture')}")
    assert (folder / "downloads" / "facture.pdf").read_bytes().startswith(b"%PDF")

    pay = _ref(snap, "button", "Payer")
    said = run(f"click {pay}")
    assert "STOPPED" in said and "49,90" in said and paid == []
    assert "REFUSED" in run("evaluate document.forms[0].submit()") and "REFUSED" in run("click-at 10 10")
    assert "WAITING" in run(f"press {_ref(snap, 'textbox', 'Nom')} Enter"), "Enter hands in the same form"
    assert paid == []
    row = wa.for_goal("g1")[0]
    fields = dict(row["fields"])
    assert fields["Nom"] == "Alice" and "hunter2secret" not in str(row)
    assert row["screenshot"] and (folder / row["screenshot"]).is_file()

    wa.decide(row["id"], True)
    _fill(run, url, name="Mallory")
    assert "STOPPED" in run(f"click {pay}") and paid == [], "other values are another question"
    _fill(run, url)
    assert "approved this click" in run(f"click {pay}")
    assert len(paid) == 1 and b"Alice" in paid[0] and b"proof" in paid[0]
    _fill(run, url)
    assert "approved this click" not in run(f"click {pay}") and len(paid) == 1, "one approval, one press"


def test_ordinary_buttons_work_and_an_unlabelled_one_is_refused(site, goal):
    url, _paid = site
    grant, folder = goal
    run = lambda command: _run(grant, folder, command)  # noqa: E731
    run(f"navigate {url}")
    snap = run("snapshot")
    assert "clicked" in run(f"click {_ref(snap, 'button', 'Suivant')}")
    unnamed = [m.group(1) for m in re.finditer(r"@e(\d+)[^\n]*button[^\n\w]*(?:\n|$)", snap)]
    assert len(unnamed) == 1, snap
    for ref in unnamed:
        assert "REFUSED" in run(f"click @e{ref}")
    assert "only a file inside" in run(f"upload {_ref(snap, 'button', 'Justificatif')} ../secret.txt")
    assert "not typed" in run(f"fill {_ref(snap, 'textbox', 'Nom')} vault://web/other.example/bob#password")
