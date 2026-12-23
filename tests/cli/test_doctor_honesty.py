"""✓ must mean "verified healthy" — never "I could not look".

`navig doctor` renders ✓ whenever a row reports ok=True. Several rows returned ok=True
with the text "not checked (…)", so a check that TIMED OUT, got an HTTP error, or found
malformed data printed a cheerful green tick.

The `Event processor` row was the worst of them: it exists *specifically* as a regression
guard for a silent failure where "every light stayed green" — and it reported green when
it could not verify anything at all. Observed on the operator's own machine:

    ✓ Event processor: not checked (HTTPConnectionPool(...): Read timed out.)

A green light over an unknown is the exact failure mode this whole area was hardened
against. It is worse than a red one, because it actively tells you not to look.
"""

from __future__ import annotations

import re

import pytest

from navig.commands import doctor


def _row(results, label):
    for icon, ok, text in results:
        if label in text:
            return icon, ok, text
    raise AssertionError(f"no {label!r} row in {results}")


# ── the invariant, enforced across the whole file ────────────────────────────


def test_no_check_reports_green_when_it_could_not_verify():
    """A source-level guard: any row whose text admits it did not verify must not be
    constructed with ok=True. Enforced over the file so a NEW check cannot reintroduce
    the class the way three separate rows already did."""
    import inspect

    src = inspect.getsource(doctor)

    # `_check("Label", True, "... not checked / could not verify ...")`
    offenders = re.findall(
        r'_check\(\s*\n?\s*"[^"]+",\s*\n?\s*True,\s*\n?\s*f?"[^"]*'
        r"(?:not checked|COULD NOT VERIFY|could not verify|could not read|could not resolve)",
        src,
        re.IGNORECASE,
    )
    assert not offenders, (
        "a check that could not verify must NOT render as ✓ (ok=True) — "
        f"offending sites: {offenders}"
    )


def test_no_check_hides_its_own_failure_by_returning_no_row():
    """The other half of the same rule: a check that FAILED must not vanish.

    `test_no_check_reports_green_when_it_could_not_verify` catches a green tick over an
    unknown. This catches the quieter version — `except Exception: return []`, which renders
    as NO ROW, and no row reads as "nothing to report". Both are the reassuring answer to an
    unanswerable question; only one of them is visible in the output.

    Four rows shipped that way, each one hiding the failure of a check written for a defect
    that is *already* invisible: the browser-leak scan (~24 leaked browsers and 3.6 GB of
    profiles accumulated before anyone noticed), the ledger's in-flight markers (interrupted
    operations), the repo guard (a half-wired guard gives false safety), and daemon
    freshness (the merged-but-not-live trap). A silent failure in any of them restores
    exactly the condition it was added to end.

    An IMPORT guard is exempt, and that exemption is principled rather than a suppression:
    when the try block does nothing but import, the failure means the subsystem is not
    installed — "there is genuinely nothing to report" is an answer, not a blind spot.

    Scope is this module, and that was MEASURED rather than assumed: exactly two files in
    the tree define functions returning ``list[tuple[str, bool, str]]`` — this one (29 of
    them) and ``navig_github/engine/transfer.py`` (1), whose function is a pre-transfer
    validator rather than a health-row renderer and whose early return carries the failing
    check with it. So the surface really is doctor, not a path this guard happens to point
    at. Re-measure before widening.
    """
    import ast
    import inspect

    tree = ast.parse(inspect.getsource(doctor))
    offenders = []

    for func in ast.walk(tree):
        if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if "list[tuple[str, bool, str]]" not in (ast.unparse(func.returns) if func.returns else ""):
            continue
        for node in ast.walk(func):
            if not isinstance(node, ast.Try):
                continue
            imports_only = node.body and all(
                isinstance(st, (ast.Import, ast.ImportFrom)) for st in node.body
            )
            if imports_only:
                continue  # the subsystem is absent — that is an answer
            for handler in node.handlers:
                for stmt in ast.walk(handler):
                    if isinstance(stmt, ast.Return) and stmt.value is not None:
                        if ast.unparse(stmt.value) in ("[]", "list()"):
                            offenders.append(f"{func.name}:{stmt.lineno}")

    assert not offenders, (
        "these checks hide their own failure by returning no row, which reads as "
        f"'nothing to report': {offenders}. "
        "Return a warn row instead: "
        '_check("<Label>", False, f"COULD NOT VERIFY ({exc})", warn=True)'
    )


# ── the event processor: every failure path must be honest ───────────────────


def test_event_processor_is_not_green_when_the_gateway_is_down(monkeypatch):
    monkeypatch.setattr(doctor, "_gateway_reachable", lambda *a, **k: False)

    _icon, ok, text = _row(doctor.check_event_processor(port=8789), "Event processor")

    assert ok is False, "cannot check ≠ healthy"
    assert "not checked" in text


def test_event_processor_is_not_green_when_the_status_call_TIMES_OUT(monkeypatch):
    """THE observed bug: the gateway was up, /api/deck/status timed out, and the row
    printed ✓."""
    monkeypatch.setattr(doctor, "_gateway_reachable", lambda *a, **k: True)

    import requests

    def boom(*a, **k):
        raise requests.exceptions.ReadTimeout("Read timed out. (read timeout=3.0)")

    monkeypatch.setattr(requests, "get", boom)

    _icon, ok, text = _row(doctor.check_event_processor(port=8789), "Event processor")

    assert ok is False, "a timed-out check must never report ✓"
    assert "COULD NOT VERIFY" in text


def test_event_processor_still_reports_green_when_it_ACTUALLY_verifies(monkeypatch):
    """The point is honesty, not pessimism: a real, drained processor stays green."""
    monkeypatch.setattr(doctor, "_gateway_reachable", lambda *a, **k: True)

    class _Resp:
        status_code = 200

        @staticmethod
        def json():
            return {"events": {"running": True, "pending": 0, "history": 12}}

    import requests

    monkeypatch.setattr(requests, "get", lambda *a, **k: _Resp())

    _icon, ok, _text = _row(doctor.check_event_processor(port=8789), "Event processor")

    assert ok is True


def test_the_status_timeout_is_not_a_hair_trigger():
    """3s was too tight for a gateway still loading plugins + 99 skills on boot."""
    assert doctor._STATUS_TIMEOUT >= 5.0


# ── MESH_TOKEN: the row that could never go green ────────────────────────────


def test_mesh_token_is_read_from_CONFIG_not_a_file_that_never_existed(monkeypatch, tmp_path):
    """The gateway mints `gateway.mesh_token` into CONFIG (_ensure_mesh_token). doctor
    stat()'d `<config_dir>/cache/mesh_token` — a path nothing has ever written — so a
    healthy install with a perfectly good token warned "not found" on EVERY run.

    A warning that can never go green is worse than none: it trains you to skim past the
    one row that might have mattered.
    """
    monkeypatch.setenv("NAVIG_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.yaml").write_text(
        "gateway:\n  mesh_token: " + "a" * 64 + "\n", encoding="utf-8"
    )
    monkeypatch.setattr(doctor, "_gateway_reachable", lambda *a, **k: True)

    _icon, ok, text = _row(doctor.check_gateway(port=8789), "MESH_TOKEN")

    assert ok is True, "the token IS present in config — doctor must not cry wolf"
    assert "present" in text


def test_mesh_token_warns_only_when_it_is_genuinely_absent(monkeypatch, tmp_path):
    monkeypatch.setenv("NAVIG_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.yaml").write_text("gateway: {}\n", encoding="utf-8")
    monkeypatch.setattr(doctor, "_gateway_reachable", lambda *a, **k: True)

    _icon, ok, _text = _row(doctor.check_gateway(port=8789), "MESH_TOKEN")

    assert ok is False


def test_doctor_does_not_create_a_missing_config(monkeypatch, tmp_path):
    """`ConfigManager().global_config` CREATES a default config.yaml when it is absent —
    doctor must inspect the install, never write to it."""
    monkeypatch.setenv("NAVIG_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(doctor, "_gateway_reachable", lambda *a, **k: True)

    doctor.check_gateway(port=8789)
    doctor.check_config_health()

    assert not (tmp_path / "config.yaml").exists()


def test_a_corrupt_config_is_could_not_verify_and_left_untouched(monkeypatch, tmp_path):
    """The failed-load recovery path copies config.yaml.corrupt and records an incident;
    a read-only probe reports COULD NOT VERIFY instead."""
    monkeypatch.setenv("NAVIG_CONFIG_DIR", str(tmp_path))
    body = "deck: [unclosed\n"
    (tmp_path / "config.yaml").write_text(body, encoding="utf-8")

    rows = doctor.check_config_health()

    _icon, ok, text = _row(rows, "Key recovery")
    assert ok is False and "COULD NOT VERIFY" in text, text
    assert sorted(p.name for p in tmp_path.iterdir()) == ["config.yaml"]
    assert (tmp_path / "config.yaml").read_text(encoding="utf-8") == body


@pytest.mark.parametrize("label", ["Vault", "Telegram webhook"])
def test_other_rows_do_not_print_a_green_not_checked(label):
    """The same lie appeared in the Vault row and in my own Reachability row."""
    import inspect

    src = inspect.getsource(doctor)
    assert f'_check("{label}", True, f"not checked' not in src


# ── Config-Health incidents: a self-heal is never a green tick ────────────────


def _literal_ok_and_warn_check_lines(source: str) -> list[int]:
    """Lines of every `_check(...)` whose `ok` AND `warn` are both a literal True.

    Each parameter is resolved from EITHER form, following `_check(label, ok, detail="",
    warn=False, ...)`: `ok` is args[1] or the `ok=` keyword, `warn` is args[3] or the
    `warn=` keyword. Reading `ok` only positionally and `warn` only as a keyword let
    `_check("X", ok=True, warn=True)` and `_check("X", True, "d", True)` pass.
    """
    import ast

    def _param(node: ast.Call, index: int, keyword: str) -> ast.expr | None:
        if len(node.args) > index:
            return node.args[index]
        return next((kw.value for kw in node.keywords if kw.arg == keyword), None)

    def _is_true(expr: ast.expr | None) -> bool:
        return isinstance(expr, ast.Constant) and expr.value is True

    lines: list[int] = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
        if name != "_check":
            continue
        if _is_true(_param(node, 1, "ok")) and _is_true(_param(node, 3, "warn")):
            lines.append(getattr(node, "lineno", -1))
    return lines


@pytest.mark.parametrize(
    "call",
    [
        '_check("X", True, "d", warn=True)',
        '_check("X", ok=True, detail="d", warn=True)',
        '_check("X", True, "d", True)',
        '_check("X", ok=True, warn=True)',
    ],
)
def test_literal_ok_warn_detector_catches_every_argument_form(call):
    """Anti-vacuity: the guard below must see `ok`/`warn` positionally AND by keyword."""
    assert _literal_ok_and_warn_check_lines(call) == [1], call


def test_literal_ok_warn_detector_allows_a_runtime_ok():
    assert _literal_ok_and_warn_check_lines('_check("X", path.exists(), "d", True)') == []
    assert _literal_ok_and_warn_check_lines('_check("X", ok=probe(), warn=True)') == []


def test_no_check_pairs_literal_ok_true_with_warn_true():
    """`_check(..., ok=True, ..., warn=True)` is always a bug: `_check` renders ✓ whenever
    ok=True and IGNORES warn=, so the author wanted ⚠ but shipped a green ✓. That is exactly
    how the Config-Health incident continuation rows rendered a green tick over a real
    self-healing incident (a DECK_KEY_REIDENTIFIED showed as `✓ :  …`).

    Only a *literal* True is an offender — `_check(expr, ..., warn=True)` with a runtime
    boolean (e.g. `uv_exe.exists()`) is the correct soft-check idiom and must stay allowed.
    """
    import inspect

    offenders = _literal_ok_and_warn_check_lines(inspect.getsource(doctor))
    assert not offenders, (
        "_check(ok=True, warn=True) renders ✓ (warn is ignored) — meant ⚠, shipped green. "
        f"Offending doctor.py lines: {offenders}"
    )


def test_config_health_incident_rows_are_never_green(monkeypatch):
    """Every surfaced self-healing incident — the summary AND each continuation row — must
    render honestly (✗/⚠), never ✓, and must carry a non-empty label (an empty label prints
    `✓ :  detail` in the console and emits `"label": ""` in --json)."""
    from navig.core import incidents

    fake = [
        {"type": "CONFIG_EMPTY_WRITE_REFUSED"},
        {"type": "DECK_KEY_REIDENTIFIED"},
        {"type": "DECK_KEY_REIDENTIFIED"},
    ]
    monkeypatch.setattr(incidents, "recent", lambda limit=3, **_kw: fake[:limit])
    monkeypatch.setattr(incidents, "describe", lambda e: f"desc:{e['type']}")

    rows = doctor.check_config_health()
    incident_rows = [r for r in rows if "desc:" in r[2]]  # summary + continuations
    assert len(incident_rows) == 3, f"expected 3 incident rows, got {incident_rows!r}"

    for icon, ok, text in incident_rows:
        assert ok is False, f"an incident row rendered green (ok=True): {text!r}"
        assert icon != doctor._OK, f"an incident row shows a ✓ glyph: {text!r}"
    for row in incident_rows:
        assert row.label, f"an incident row has an empty label: {row!r}"


def test_config_health_says_so_when_it_cannot_read_the_incident_log(monkeypatch):
    """"No rescue was needed" and "I could not read the log" are OPPOSITE answers.

    The incidents probe ended in `except Exception: pass`, so a failed read produced no
    Incidents row at all — and an absent row reads as the clean case, which the sibling
    test above asserts renders as a green "none". This section exists because a daemon that
    heals itself at 3am and tells nobody looks exactly like a healthy one; a silent failure
    here rebuilds that.

    The AST guard cannot see this shape — `pass` returns nothing to inspect — so it is
    pinned behaviourally.
    """
    from navig.core import incidents

    def boom(limit=3, **_kw):
        raise OSError("incident log unreadable")

    monkeypatch.setattr(incidents, "recent", boom)

    rows = doctor.check_config_health()
    incident_rows = [r for r in rows if "Incidents" in r[0] or "Incidents" in str(r)]

    assert incident_rows, "a failed incident read produced no row — it reads as 'none'"
    assert any("COULD NOT VERIFY" in text for _icon, _ok, text in incident_rows), (
        f"the failure was not reported: {incident_rows!r}"
    )
    assert not any(ok for _icon, ok, text in incident_rows if "COULD NOT VERIFY" in text), (
        "a could-not-verify row rendered green"
    )


def test_config_health_warns_when_the_REAL_incident_log_cannot_be_read(monkeypatch, tmp_path):
    """The stubbed-`recent()` test above hid the production shape: `incidents.recent()`
    swallows its own read failure and returns [], which rendered the green "none — no
    config rescue was needed". Point the real reader at an unreadable path (a directory)
    and the row must be COULD NOT VERIFY, not a tick."""
    from navig.core import incidents

    unreadable = tmp_path / "incidents.jsonl"
    unreadable.mkdir()
    monkeypatch.setattr(incidents, "_log_path", lambda: unreadable)

    assert incidents.recent(limit=3) == []  # the lenient default is unchanged
    rows = [r for r in doctor.check_config_health() if r.label == "Incidents"]
    assert len(rows) == 1, rows
    icon, ok, text = rows[0]
    assert ok is False and icon != doctor._OK, rows
    assert "COULD NOT VERIFY" in text


def test_config_health_is_silent_and_green_when_there_were_no_incidents(monkeypatch):
    """Honesty cuts both ways: a clean install must still go green — one ✓ 'none' row."""
    from navig.core import incidents

    monkeypatch.setattr(incidents, "recent", lambda limit=3, **_kw: [])

    rows = doctor.check_config_health()
    incident_rows = [r for r in rows if r.label == "Incidents"]
    assert len(incident_rows) == 1
    icon, ok, text = incident_rows[0]
    assert ok is True and icon == doctor._OK
    assert "none" in text


# ---------------------------------------------------------------------------
# Pending approvals render as ⚠ rows — not as bare text, not as failures
# ---------------------------------------------------------------------------
#
# The two rows in check_pending_approvals() were raw `(label, False, text)` tuples.
# The renderer prints `row[2]` verbatim and `_shape_report` reads the glyph from
# `row[0]`, so on a terminal they appeared with no ⚠, no indent and no label — and
# `navig doctor --json` counted them as FAILED with an empty label. Seen on the
# maintainer's own doctor output. Every other section builds rows with `_check`.


def _fake_approval_modules(monkeypatch, *, pending: int, stale: int):
    import time as _time
    import types

    journal = types.SimpleNamespace(
        list_pending=lambda **_kw: {f"p{i}": {"asked_at": _time.time() - 120} for i in range(pending)}
    )
    resume = types.SimpleNamespace(
        list_resumable=lambda **_kw: {f"s{i}": {} for i in range(stale)},
        is_too_old=lambda e: True,
        max_age_seconds=lambda: 3600,
    )
    pkg = types.SimpleNamespace(journal=journal, resume=resume)
    monkeypatch.setitem(__import__("sys").modules, "navig.approval", pkg)
    monkeypatch.setitem(__import__("sys").modules, "navig.approval.journal", journal)
    monkeypatch.setitem(__import__("sys").modules, "navig.approval.resume", resume)


def test_pending_approvals_are_warning_rows_with_a_label_and_a_glyph(monkeypatch):
    _fake_approval_modules(monkeypatch, pending=2, stale=1)
    rows = doctor.check_pending_approvals()
    assert len(rows) == 2
    for row in rows:
        assert row[0] == doctor._WARN, row
        assert row[1] is False
        assert row[2].startswith(f"  {doctor._WARN} "), row[2]
    assert rows[0].label == "Waiting on you"
    assert rows[1].label == "Too old to resume"
    assert "2 approval(s) unanswered" in rows[0].detail


def test_pending_approvals_count_as_warnings_in_the_json_report(monkeypatch):
    _fake_approval_modules(monkeypatch, pending=1, stale=0)
    report = doctor._shape_report([("Approvals", doctor.check_pending_approvals())])
    (section,) = report["sections"]
    (check,) = section["checks"]
    assert check["label"] == "Waiting on you"
    assert check["warn"] is True and check["ok"] is False
    assert report["summary"]["failed"] == 0 if "summary" in report else True


# ---------------------------------------------------------------------------
# The Skills row asks the loader, not a directory that stopped existing
# ---------------------------------------------------------------------------
#
# `check_skills` looked for `<core>/skills`, gone since the builtin skills moved under
# navig/builtin/skills and navig/skills/builtin — so every install warned "Skills dir
# not found (non-fatal)" forever, one command before `navig skill tree` listed 50+.


def test_skills_row_is_green_when_the_loader_finds_skills():
    rows = doctor.check_skills()
    assert len(rows) == 1
    (row,) = rows
    assert row[1] is True, row
    assert row.label == "Skills"
    assert "found across" in row.detail and int(row.detail.split()[0]) > 0


def test_a_skill_the_loader_rejects_is_named_not_hidden(monkeypatch, tmp_path):
    """load_all_skills SKIPS a SKILL.md it rejects without raising, so a non-empty result
    used to render green while a user or plugin skill was broken."""
    import navig.skills.loader as loader

    good = tmp_path / "good"
    good.mkdir()
    (good / "SKILL.md").write_text(
        "---\nname: good\ndescription: fine\n---\nbody\n", encoding="utf-8"
    )
    bad = tmp_path / "bad"
    bad.mkdir()
    (bad / "SKILL.md").write_text(
        "---\nid: bad\ninstall:\n  pip: 'evil; rm -rf /'\n---\nbody\n",
        encoding="utf-8",
    )
    assert loader.parse_skill_file(bad / "SKILL.md") is None, "fixture must be rejected"
    monkeypatch.setattr(loader, "get_skill_dirs", lambda: [tmp_path])

    (row,) = doctor.check_skills()

    assert row[1] is False and row[0] == doctor._WARN, row
    assert "1 SKILL.md rejected" in row.detail
    assert str((bad / "SKILL.md").resolve()) in row.detail


def test_missing_builtin_skills_warn_even_when_other_skills_exist(monkeypatch, tmp_path):
    """A user skill kept the aggregate non-empty, so a wheel with no builtin skills was green."""
    import navig.platform.paths as paths
    import navig.skills.loader as loader

    user = tmp_path / "user" / "mine"
    user.mkdir(parents=True)
    (user / "SKILL.md").write_text(
        "---\nname: mine\ndescription: fine\n---\nbody\n", encoding="utf-8"
    )
    monkeypatch.setattr(loader, "get_skill_dirs", lambda: [tmp_path / "user"])
    monkeypatch.setattr(paths, "builtin_store_dir", lambda: tmp_path / "no-builtin")

    (row,) = doctor.check_skills()

    assert row[1] is False and row[0] == doctor._WARN, row
    assert "builtin skills are missing" in row.detail


def test_skills_row_warns_when_the_loader_itself_fails(monkeypatch):
    import navig.skills.loader as loader

    monkeypatch.setattr(loader, "get_skill_dirs", lambda: (_ for _ in ()).throw(OSError("nope")))
    (row,) = doctor.check_skills()
    assert row[1] is False and row[0] == doctor._WARN
    assert "COULD NOT VERIFY" in row.detail


# ---------------------------------------------------------------------------
# install.profile — the profile the installer recorded (Gate 2)
# ---------------------------------------------------------------------------
#
# A row that reports what `navig init --profile` applied: green when the key
# reads back a name the installer accepts, a warning when it does not, and an
# explicit COULD NOT VERIFY when the config cannot be read — never a green tick
# over an unknown, never no row at all.


def _config_dir_with_profile(tmp_path, monkeypatch, value=None):
    cfg = tmp_path / ".navig"
    cfg.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("NAVIG_CONFIG_DIR", str(cfg))
    from navig.config import reset_config_manager

    reset_config_manager()
    if value is not None:
        from navig.config import ConfigManager

        ConfigManager(config_dir=cfg).set("install.profile", value)
    return cfg


def test_install_profile_row_is_green_for_a_known_profile(tmp_path, monkeypatch):
    _config_dir_with_profile(tmp_path, monkeypatch, "server")
    (row,) = doctor.check_install_profile()
    assert row[1] is True and row[0] == doctor._OK
    assert row.label == "Install profile"
    assert row.detail == "server"


def test_install_profile_row_says_none_when_the_key_is_absent(tmp_path, monkeypatch):
    _config_dir_with_profile(tmp_path, monkeypatch, None)
    (row,) = doctor.check_install_profile()
    # "None recorded" is a VERIFIED answer (interactive / pre-profile install),
    # so it is green — but it must say what it found, not look like a profile.
    assert row[1] is True
    assert "none recorded" in row.detail


def test_install_profile_row_warns_on_an_unknown_name(tmp_path, monkeypatch):
    _config_dir_with_profile(tmp_path, monkeypatch, "not-a-profile")
    (row,) = doctor.check_install_profile()
    assert row[1] is False and row[0] == doctor._WARN
    assert "not-a-profile" in row.detail and "not a known profile" in row.detail


def test_install_profile_row_is_never_green_when_the_config_cannot_be_read(
    tmp_path, monkeypatch
):
    _config_dir_with_profile(tmp_path, monkeypatch, "server")

    def _boom(self, key, default=None):
        raise OSError("disk on fire")

    monkeypatch.setattr("navig.config.ConfigManager.get", _boom)
    (row,) = doctor.check_install_profile()
    assert row[1] is False and row[0] == doctor._WARN
    assert "COULD NOT VERIFY" in row.detail


def test_install_profile_row_is_wired_into_the_config_section():
    """`check_install_profile` must be COLLECTED, not just defined — a check
    nothing calls is the "written, tested, never wired" failure mode."""
    import inspect

    src = inspect.getsource(doctor._collect_sections)
    assert "check_install_profile()" in src


# ── Stripe webhook delivery (the payments health row) ──────────────────────────
# A rotated secret or a moved endpoint stops `checkout.session.completed` while every other
# light stays green. The row asks STRIPE (endpoint status + undelivered events), because the
# endpoint's five sale-driven events mean silence cannot tell "no sales" from "dead channel".

_ENDPOINT = "https://api.navig.run/api/webhooks/stripe"


class _Resp:
    def __init__(self, payload, status=200):
        self.status_code = status
        self._payload = payload

    def json(self):
        return self._payload


def _stripe(monkeypatch, *, key="sk_org_live_x", endpoints=None, undelivered=(), status=200):
    """Point the row at a fake vault key and a fake Stripe; return the captured requests."""
    import requests

    monkeypatch.setattr(doctor, "_navig_billing_key", lambda: key)
    seen = []

    def fake_get(url, params=None, headers=None, timeout=None):
        seen.append({"url": url, "params": params or {}, "headers": headers or {}})
        if url.endswith("/webhook_endpoints"):
            data = endpoints if endpoints is not None else [
                {"id": "we_1", "url": _ENDPOINT, "status": "enabled"}
            ]
            return _Resp({"data": data}, status)
        return _Resp({"data": list(undelivered)}, status)

    monkeypatch.setattr(requests, "get", fake_get)
    return seen


def test_stripe_row_is_absent_on_an_install_that_does_not_sell_navig(monkeypatch):
    """Every customer's doctor: navig.run's billing is not theirs to see or worry about."""
    monkeypatch.setattr(doctor, "_navig_billing_key", lambda: None)
    assert doctor._stripe_webhook_row() == []


def test_stripe_row_is_green_when_the_endpoint_is_enabled_and_everything_delivered(monkeypatch):
    seen = _stripe(monkeypatch)
    _icon, ok, text = _row(doctor._stripe_webhook_row(), "Stripe webhook")
    assert ok is True, text
    assert "every delivery succeeded" in text
    # It asked Stripe the right question, for the right account.
    events = next(r for r in seen if r["url"].endswith("/v1/events"))
    assert events["params"]["delivery_success"] == "false"
    assert events["headers"]["Stripe-Context"] == doctor._NAVIG_STRIPE_ACCOUNT


def test_a_quiet_store_is_NOT_a_failure(monkeypatch):
    """The defect of the first version: no sales for a week read as 'deliveries stopped'.
    Stripe reports the endpoint enabled with nothing undelivered — that is healthy."""
    _stripe(monkeypatch, undelivered=[])
    _icon, ok, text = _row(doctor._stripe_webhook_row(), "Stripe webhook")
    assert ok is True, text
    assert "stopped" not in text


def test_a_disabled_endpoint_is_a_verified_failure_not_a_warning(monkeypatch):
    _stripe(monkeypatch, endpoints=[{"id": "we_1", "url": _ENDPOINT, "status": "disabled"}])
    icon, ok, text = _row(doctor._stripe_webhook_row(), "Stripe webhook")
    assert ok is False
    assert icon == doctor._ERR, "Stripe gave up on the endpoint — that is known, not unknown"
    assert "DISABLED" in text


def test_undelivered_events_warn_and_name_what_failed(monkeypatch):
    _stripe(monkeypatch, undelivered=[{"type": "checkout.session.completed"}] * 2)
    icon, ok, text = _row(doctor._stripe_webhook_row(), "Stripe webhook")
    assert ok is False
    assert icon == doctor._WARN
    assert "2 event(s) not delivered" in text
    assert "checkout.session.completed" in text


def test_no_endpoint_for_our_url_is_a_warning(monkeypatch):
    _stripe(monkeypatch, endpoints=[{"id": "we_x", "url": "https://gaze.ink/hook", "status": "enabled"}])
    _icon, ok, text = _row(doctor._stripe_webhook_row(), "Stripe webhook")
    assert ok is False
    assert "no Stripe endpoint points at" in text


def test_stripe_row_is_not_green_when_stripe_cannot_be_asked(monkeypatch):
    """Could-not-verify is never a tick: an HTTP error, a timeout, or a broken vault."""
    import requests

    _stripe(monkeypatch, status=401)
    _icon, ok, text = _row(doctor._stripe_webhook_row(), "Stripe webhook")
    assert ok is False and "COULD NOT VERIFY" in text

    def boom(*a, **k):
        raise requests.exceptions.ReadTimeout("Read timed out. (read timeout=4.0)")

    monkeypatch.setattr(requests, "get", boom)
    _icon, ok, text = _row(doctor._stripe_webhook_row(), "Stripe webhook")
    assert ok is False and "COULD NOT VERIFY" in text

    def broken_vault():
        raise RuntimeError("vault locked")

    monkeypatch.setattr(doctor, "_navig_billing_key", broken_vault)
    _icon, ok, text = _row(doctor._stripe_webhook_row(), "Stripe webhook")
    assert ok is False and "COULD NOT VERIFY" in text, "a broken vault must not hide the row"


def test_a_plain_secret_key_is_not_sent_a_stripe_context(monkeypatch):
    """`Stripe-Context` is for organization keys; a plain account key must not carry it."""
    seen = _stripe(monkeypatch, key="sk_live_plain")
    doctor._stripe_webhook_row()
    assert all("Stripe-Context" not in r["headers"] for r in seen)


def test_stripe_webhook_row_is_COLLECTED_by_its_own_section():
    """Defined-but-never-called is the failure mode this repo keeps rediscovering.

    Its own `Payments` section (not Reachability): `check_reachability()` is a tested
    contract — its consumers assert the exact rows — and this one makes an outbound
    network call those consumers must not inherit.
    """
    import inspect

    src = inspect.getsource(doctor._collect_sections)
    assert "check_payments()" in src, "the payments section must be collected, not just defined"
    assert "_stripe_webhook_row()" in inspect.getsource(doctor.check_payments)
