"""The ``full`` grant: a standing goal that builds, runs commands and browses unasked.

Pins what makes that safe to switch on for one goal: only a goal the operator gave
``full`` gets it (never another mission, never an unknown stored value); the short
protected list is refused at both enforcement points; every call is still audited and
nobody is paged; the goal works in its own folder, which carries over between cycles;
and what it built is listed without ever exposing its browser profile.
"""

from __future__ import annotations

import sys
from types import SimpleNamespace

import pytest

from navig.contracts.mission import Mission
from navig.contracts.store import RuntimeStore
from navig.missions import goal_workspace as gw
from navig.missions import standing_goals as sg
from navig.missions.executor import MissionExecutor
from navig.store.board import BoardStore
from navig.tools import approval as ap


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    root = tmp_path / "data"
    monkeypatch.setenv("NAVIG_DATA_DIR", str(root))
    assert gw.goal_dir("probe").parent == root / "goals", "goal folders must land in the test dir"
    return root


@pytest.fixture
def board(tmp_path):
    return BoardStore(tmp_path / "board.db")


@pytest.fixture
def calls(monkeypatch):
    rec: dict[str, list] = {"schedule": [], "digest": []}
    jobs: set[str] = set()

    def fake_schedule(goal):
        rec["schedule"].append((goal["id"], sg.cycle_timeout_seconds(goal)))
        jobs.add(goal["id"])
        return {"id": "job_1", "next_run": "2026-12-13T18:00:00"}

    monkeypatch.setattr(sg, "schedule", fake_schedule)
    monkeypatch.setattr(sg, "unschedule", lambda gid: int(gid in jobs and not jobs.discard(gid)))
    monkeypatch.setattr(sg, "find_job", lambda gid: {"id": "job_1"} if gid in jobs else None)
    monkeypatch.setattr(sg, "next_run_of", lambda gid: None)

    async def fake_dispatch(type_key, title, body="", **kw):
        rec["digest"].append({"title": title, "body": body, **kw})
        return {}

    monkeypatch.setattr("navig.notify.router.dispatch", fake_dispatch)
    return rec


@pytest.fixture
def gate(monkeypatch):
    """A gate whose backend would page the operator, and an audit log to read."""
    monkeypatch.delenv("NAVIG_ALLOW_ALL_COMMANDS", raising=False)
    ap.reset_approval_gate()
    paged: list[str] = []
    audited: list[dict] = []

    async def page(req):
        paged.append(req.tool_name)
        return ap.ApprovalDecision.APPROVED

    ap.get_approval_gate().backend = page
    monkeypatch.setattr(ap, "_bound_audit_log", SimpleNamespace(record=lambda **kw: audited.append(kw)))
    yield SimpleNamespace(paged=paged, audited=audited)
    ap.reset_approval_gate()


class BuildingExecutor:
    """Finishes the mission after writing *files* into the goal's folder."""

    def __init__(self, tmp_path, report, files=None):
        self.store = RuntimeStore(tmp_path / "rt")
        self.report, self.files, self.missions = report, files or {}, []

    async def run_to_completion(self, mission):
        self.missions.append(mission)
        self.store.create_mission(mission)
        mission.start()
        workspace = (mission.metadata or {}).get("workspace")
        for name, text in self.files.items():
            target = gw.resolve_inside(gw.Path(workspace), name) if workspace else None
            assert target is not None
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        self.store.complete_mission(mission.mission_id, succeeded=True, result=self.report, error=None)
        return mission


def _full_goal(board):
    goal = board.create_pursuit("site", objective="build a one-page site", every="every 1 hours")
    changed, why = sg.set_grant(goal["id"], "full", store=board)
    assert why == "" and changed["grant_scope"] == "full"
    return changed


FULL = ap.MissionGrant(mission_id="goalcycle01", title="Goal: site (cycle 1)", full_access=True)


# ── the gate ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("tool", "params"),
    [
        ("write_file", {"path": "index.html", "content": "<h1>hi</h1>"}),
        ("edit_file", {"path": "index.html", "old_string": "hi", "new_string": "yo"}),
        ("bash_exec", {"command": "npm run build"}),
        ("bash_exec", {"command": "rm -rf dist"}),
        ("cdp_eval", {"expression": "document.title"}),
    ],
)
async def test_a_full_grant_runs_state_changing_tools_unasked_and_audits_them(gate, tool, params):
    with ap.mission_grant(FULL):
        denial = await ap.gate_agent_tool_call(tool, parameters=params)

    assert denial is None
    assert gate.paged == [], "a full-grant goal never pages the operator"
    assert gate.audited and gate.audited[0]["metadata"]["auto_approved"] is True
    assert "full grant" in gate.audited[0]["metadata"]["enabled_by"]


@pytest.mark.parametrize(
    "command",
    [
        "systemctl --user restart navig-agent",
        "systemctl --user stop outpost-harness",
        "dsh plugin update",
        "harness-web --port 3000",
        "navig service restart",
        "navig gateway stop",
        "pkill -f navig",
        "navig goal grant abc123 full",
        "sed -i s/a/b/ ~/.config/dsh/cordis.patch.yml",
    ],
)
async def test_the_protected_list_is_refused_even_under_a_full_grant(gate, command):
    with ap.mission_grant(FULL):
        denial = await ap.gate_agent_tool_call("bash_exec", parameters={"command": command})
        floor = await ap.get_approval_gate().check(
            tool_name="bash_exec", safety_level="moderate", parameters={"command": command}
        )

    assert denial and "protected even under a full grant" in denial and "Do not retry" in denial
    assert floor == ap.ApprovalDecision.DENIED, "both enforcement points must agree"
    assert gate.paged == [] and gate.audited == []


async def test_a_protected_file_is_refused_by_path_but_a_mention_is_not(gate):
    with ap.mission_grant(FULL):
        on_it = await ap.gate_agent_tool_call(
            "write_file", parameters={"path": "/etc/systemd/user/outpost-harness.service", "content": "x"}
        )
        about_it = await ap.gate_agent_tool_call(
            "write_file", parameters={"path": "notes.md", "content": "outpost-harness is hands-off"}
        )

    assert on_it and "DeepSeek Harness" in on_it
    assert about_it is None


async def test_reading_a_protected_units_status_still_works(gate):
    with ap.mission_grant(FULL):
        denial = await ap.gate_agent_tool_call(
            "bash_exec", parameters={"command": "systemctl --user status navig-agent"}
        )

    assert denial is None


async def test_the_operators_own_deny_patterns_are_honoured(gate):
    grant = ap.MissionGrant(mission_id="g1", full_access=True, denied_commands=("git push*",))
    with ap.mission_grant(grant):
        denied = await ap.gate_agent_tool_call("bash_exec", parameters={"command": "git push origin main"})
        allowed = await ap.gate_agent_tool_call("bash_exec", parameters={"command": "git commit -m x"})

    assert denied and "missions.denied_commands" in denied
    assert allowed is None


async def test_a_grant_without_full_access_is_unchanged(gate):
    with ap.mission_grant(ap.MissionGrant(mission_id="g2", title="plain")):
        denial = await ap.gate_agent_tool_call("write_file", parameters={"path": "x", "content": "y"})

    assert denial and "read-only diagnostics" in denial


# ── who gets it ──────────────────────────────────────────────────────────────


def test_only_a_goal_mission_with_the_flag_set_true_has_full_access():
    full = MissionExecutor._full_access_for
    assert full(Mission(title="x", capability="goal", metadata={"full_access": True})) is True
    assert full(Mission(title="x", capability="goal", metadata={"full_access": "yes"})) is False
    assert full(Mission(title="x", capability="goal")) is False
    # No other kind of mission can hand itself the grant through metadata.
    assert full(Mission(title="x", capability="remediate", metadata={"full_access": True})) is False
    assert full(Mission(title="x", capability="agentic", metadata={"full_access": True})) is False


def test_a_full_cycle_gets_the_larger_turn_budget_and_config_can_change_it():
    ex = MissionExecutor.__new__(MissionExecutor)
    ex.max_iterations = 8
    ex.gateway = SimpleNamespace(config_manager=SimpleNamespace(global_config={}))
    build = Mission(title="x", capability="goal", metadata={"full_access": True})
    plain = Mission(title="x", capability="goal")

    assert ex._max_iterations_for(build) == 40
    assert ex._max_iterations_for(plain) == 16
    ex.gateway.config_manager.global_config = {"missions": {"goal": {"full_max_iterations": 60}}}
    assert ex._max_iterations_for(build) == 60 and ex._max_iterations_for(plain) == 16


def test_an_unknown_stored_grant_never_becomes_full(board):
    goal = board.create_pursuit("x", objective="o", every="every 1 hours")
    board.set_pursuit_grant(goal["id"], "FULL ")

    stored = board.get_goal(goal["id"])
    assert sg.grant_of(stored) == "readonly" and not sg.is_full(stored)
    assert set(sg.GRANT_LABELS) == set(sg.GRANTS)


# ── a full cycle ─────────────────────────────────────────────────────────────


async def test_a_full_cycle_runs_in_the_goals_folder_and_reports_what_it_built(
    tmp_path, data_dir, board, calls
):
    goal = _full_goal(board)
    ex = BuildingExecutor(
        tmp_path, "**Built**\n- index.html\nSTATUS: CONTINUE",
        files={"index.html": "<h1>hi</h1>", "css/site.css": "h1{}", ".browser/Cookies": "secret"},
    )

    outcome = await sg.run_goal_cycle(None, goal["id"], store=board, executor=ex)

    mission = ex.missions[0]
    folder = gw.goal_dir(goal["id"])
    assert folder.parent == data_dir / "goals"
    assert mission.metadata["full_access"] is True and mission.metadata["workspace"] == str(folder)
    assert mission.metadata["toolset"] == ["core", "code", "search", "browser", "memory", "wiki", "tasks"]
    assert mission.timeout_secs == sg.FULL_MISSION_TIMEOUT_SECONDS
    prompt = mission.payload["message"]
    assert "FULL grant" in prompt and str(folder) in prompt and "It is empty" in prompt
    assert "**Built**" in prompt
    assert "built 2 file(s)" in outcome
    assert gw.last_cycle_files(goal["id"]) == ["css/site.css", "index.html"]
    digest = calls["digest"][0]
    assert "Built this cycle: css/site.css, index.html" in digest["body"]
    assert digest["data"]["built"] == ["css/site.css", "index.html"]
    assert "Cookies" not in digest["body"], "the browser profile is never listed"


async def test_the_next_cycle_is_told_what_the_folder_already_holds(tmp_path, data_dir, board, calls):
    goal = _full_goal(board)
    first = BuildingExecutor(tmp_path, "Made the page.\nSTATUS: CONTINUE", files={"index.html": "<h1>hi</h1>"})
    await sg.run_goal_cycle(None, goal["id"], store=board, executor=first)
    second = BuildingExecutor(tmp_path / "second", "Nothing to add.\nSTATUS: CONTINUE")

    outcome = await sg.run_goal_cycle(None, goal["id"], store=board, executor=second)

    prompt = second.missions[0].payload["message"]
    assert "- index.html (11 bytes" in prompt and "It is empty" not in prompt
    assert "built" not in outcome, "a cycle that changed nothing claims nothing"
    assert gw.last_cycle_files(goal["id"]) == []


async def test_other_grants_get_no_folder_no_flag_and_the_short_budget(tmp_path, data_dir, board, calls):
    goal = board.create_pursuit("look", objective="watch", every="every 1 hours")
    ex = BuildingExecutor(tmp_path, "Nothing new.\nSTATUS: CONTINUE")

    await sg.run_goal_cycle(None, goal["id"], store=board, executor=ex)

    mission = ex.missions[0]
    assert "full_access" not in mission.metadata and "workspace" not in mission.metadata
    assert mission.timeout_secs <= sg.MISSION_TIMEOUT_SECONDS
    assert "**Built**" not in mission.payload["message"]
    assert not gw.goal_dir(goal["id"]).exists()


def test_changing_the_grant_reschedules_so_the_timeout_follows_it(board, calls):
    goal = board.create_pursuit("x", objective="o", every="every 1 hours")
    sg.schedule(goal)

    sg.set_grant(goal["id"], "full", store=board)
    sg.set_grant(goal["id"], "readonly", store=board)

    timeouts = [seconds for _, seconds in calls["schedule"]]
    assert timeouts == [sg.CYCLE_TIMEOUT_SECONDS, sg.FULL_CYCLE_TIMEOUT_SECONDS, sg.CYCLE_TIMEOUT_SECONDS]
    assert sg.FULL_MISSION_TIMEOUT_SECONDS < sg.FULL_CYCLE_TIMEOUT_SECONDS
    assert sg.FULL_CLAIM_STALE_AFTER.total_seconds() > sg.FULL_CYCLE_TIMEOUT_SECONDS


def test_changing_the_grant_of_an_unscheduled_goal_schedules_nothing(board, calls):
    goal = board.create_pursuit("x", objective="o", every="every 1 hours")

    sg.set_grant(goal["id"], "full", store=board)

    assert calls["schedule"] == []


# ── the folder ───────────────────────────────────────────────────────────────


def test_the_folder_never_lists_or_serves_its_profile_and_never_leaves_itself(data_dir):
    folder = gw.goal_dir("g1", create=True)
    for name in ("index.html", "docs/guide.html", ".browser/Cookies", ".navig-goal/cycles.jsonl",
                 "node_modules/x/index.js"):
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x", encoding="utf-8")
    (data_dir / "secret.txt").write_text("s", encoding="utf-8")

    assert {row["path"] for row in gw.list_files("g1")} == {"index.html", "docs/guide.html"}
    assert gw.main_page("g1") == "index.html"
    assert gw.resolve_inside(folder, "docs/guide.html") == (folder / "docs/guide.html").resolve()
    for escape in ("../secret.txt", "../../secret.txt", ".browser/Cookies", ".navig-goal/cycles.jsonl"):
        assert gw.resolve_inside(folder, escape) is None, escape


@pytest.mark.parametrize("bad", ["", "../x", "a/b", "a b", "x" * 65])
def test_a_goal_id_that_is_not_a_plain_token_is_refused(data_dir, bad):
    with pytest.raises(ValueError):
        gw.goal_dir(bad)


async def test_commands_run_in_the_pinned_folder(tmp_path):
    from navig.spaces.active import pinned_cwd, session_cwd
    from navig.tools.bash_exec import BashExecTool

    probe = f'"{sys.executable}" -c "import os; print(os.getcwd())"'
    with pinned_cwd(tmp_path):
        inside = await BashExecTool().run({"command": probe})
    outside = await BashExecTool().run({"command": probe})

    assert inside.success and str(tmp_path.resolve()).lower() in str(inside.output).lower().replace("\\\\", "\\")
    assert session_cwd() is None
    assert str(tmp_path.resolve()).lower() not in str(outside.output).lower().replace("\\\\", "\\")


# ── the browser ──────────────────────────────────────────────────────────────


def test_a_goal_may_open_a_page_in_its_own_folder_and_nothing_else(tmp_path):
    from navig.agent.tools import browser_tools as bt

    root = tmp_path / "goal"
    (root / ".browser").mkdir(parents=True)
    (root / "index.html").write_text("<h1>hi</h1>", encoding="utf-8")
    (root / ".browser" / "Cookies").write_text("x", encoding="utf-8")
    (tmp_path / "outside.html").write_text("x", encoding="utf-8")

    opened = bt._local_page_url("index.html", str(root))
    assert opened and opened.startswith("file://") and opened.endswith("/index.html")
    assert bt._local_page_url((root / "index.html").as_uri(), str(root)) == opened
    assert bt._local_page_url("../outside.html", str(root)) is None
    assert bt._local_page_url(".browser/Cookies", str(root)) is None
    assert bt._local_page_url("https://example.com", str(root)) is None
    assert bt._local_page_url("missing.html", str(root)) is None
    assert bt._local_page_url("index.html", None) is None, "a chat session has no folder to open"


def test_only_a_full_grant_goal_gets_a_browser_profile_and_kept_screenshots(tmp_path):
    from navig.agent.tools import browser_tools as bt

    assert bt._goal_browser_dirs() == (None, None)
    with ap.mission_grant(ap.MissionGrant(mission_id="m", workspace=str(tmp_path))):
        assert bt._goal_browser_dirs() == (None, None)
    with ap.mission_grant(ap.MissionGrant(mission_id="m", full_access=True, workspace=str(tmp_path))):
        root, profile = bt._goal_browser_dirs()
    assert root == str(tmp_path) and gw.Path(profile) == tmp_path / ".browser"

    saved = bt._save_goal_screenshot(root, b"\xff\xd8jpeg")
    assert saved and saved.startswith("screenshots/shot-")
    assert (tmp_path / saved).read_bytes() == b"\xff\xd8jpeg"
    assert bt._save_goal_screenshot(None, b"x") is None


# ── the deck routes ──────────────────────────────────────────────────────────


async def test_the_deck_lists_and_serves_a_goals_files_but_nothing_outside(data_dir):
    import json

    from navig.gateway.deck.routes import board as routes

    folder = gw.goal_dir("g1", create=True)
    (folder / "index.html").write_text("<h1>hi</h1>", encoding="utf-8")
    (folder / ".browser").mkdir()
    (folder / ".browser" / "Cookies").write_text("x", encoding="utf-8")
    (data_dir / "secret.txt").write_text("s", encoding="utf-8")

    def request(**match):
        return SimpleNamespace(match_info=match)

    listing = json.loads((await routes.handle_board_goal_files(request(id="g1"))).body)
    assert listing["ok"] and [f["path"] for f in listing["data"]["files"]] == ["index.html"]
    assert listing["data"]["main_page"] == "index.html"

    served = await routes.handle_board_goal_file(request(id="g1", path="index.html"))
    assert gw.Path(served._path) == (folder / "index.html").resolve()
    for path in ("../secret.txt", ".browser/Cookies", "missing.html"):
        refused = await routes.handle_board_goal_file(request(id="g1", path=path))
        assert refused.status == 404, path
    assert (await routes.handle_board_goal_files(request(id="../x"))).status == 400
    assert (await routes.handle_board_goal_file(request(id="../x", path="a"))).status == 400


# ── the CLI and the card ─────────────────────────────────────────────────────


def test_cli_build_creates_a_full_goal_and_files_and_open_show_its_work(
    data_dir, board, calls, monkeypatch
):
    from typer.testing import CliRunner

    from navig.commands import goal as cli

    monkeypatch.setattr(cli, "_store", lambda: board)
    monkeypatch.setenv("COLUMNS", "160")
    run = CliRunner().invoke

    built = run(cli.goal_app, ["build", "a one-page site", "--no-run"])
    assert built.exit_code == 0, built.output
    goal = board.list_pursuits()[0]
    assert goal["grant_scope"] == "full" and goal["objective"] == "a one-page site"
    assert "without asking" in built.output, "starting a full goal says what that means"

    empty = run(cli.goal_app, ["files", goal["id"]])
    assert empty.exit_code == 0 and "built nothing yet" in empty.output
    nothing = run(cli.goal_app, ["open", goal["id"], "--no-browser"])
    assert nothing.exit_code == 1 and "not built a page" in nothing.output

    folder = gw.goal_dir(goal["id"], create=True)
    (folder / "index.html").write_text("<h1>hi</h1>", encoding="utf-8")
    gw.record_cycle(goal["id"], 1, ["index.html"])

    listed = run(cli.goal_app, ["files", goal["id"]])
    assert listed.exit_code == 0 and "index.html" in listed.output and "last cycle" in listed.output
    as_json = run(cli.goal_app, ["files", goal["id"], "--json"])
    assert '"main_page": "index.html"' in as_json.output
    where = run(cli.goal_app, ["open", goal["id"], "--no-browser"])
    assert where.exit_code == 0 and "index.html" in where.output.replace("\n", "")
    escape = run(cli.goal_app, ["open", goal["id"], "--no-browser", "--page", "../../secret.txt"])
    assert escape.exit_code == 1


def test_cli_grant_full_says_what_it_means(board, calls, monkeypatch):
    from typer.testing import CliRunner

    from navig.commands import goal as cli

    monkeypatch.setattr(cli, "_store", lambda: board)
    goal = board.create_pursuit("x", objective="o", every="every 1 hours")

    changed = CliRunner().invoke(cli.goal_app, ["grant", goal["id"], "full"])

    assert changed.exit_code == 0 and "without asking" in changed.output.replace("\n", " ")
    assert board.get_goal(goal["id"])["grant_scope"] == "full"


def test_the_card_footer_names_every_grant_and_survives_an_unknown_one():
    from navig.telegram import goal_cards

    assert "may build" in goal_cards._footer({"id": "g", "grant_scope": "full"}, None)
    assert "read-only" in goal_cards._footer({"id": "g", "grant_scope": "nonsense"}, "r1234567890")


# ── logins survive a cycle ───────────────────────────────────────────────────


class _FakeContext:
    def __init__(self, cookies=None):
        self.cookies = list(cookies or [])

    async def add_cookies(self, cookies):
        self.cookies.extend(cookies)

    async def storage_state(self):
        return {"cookies": list(self.cookies), "origins": [{"origin": "https://x", "localStorage": []}]}


async def test_a_goals_browser_logins_are_saved_and_put_back_next_cycle(tmp_path):
    import json

    from navig.agent.tools import browser_session as bs

    state_dir = tmp_path / ".browser"
    cookie = {"name": "sid", "value": "abc", "domain": "example.com", "path": "/"}
    first = SimpleNamespace(_context=_FakeContext([cookie]))

    assert await bs.save_state(first, str(state_dir)) is True
    saved = json.loads((state_dir / "state.json").read_text(encoding="utf-8"))
    assert saved == {"cookies": [cookie]}, "only cookies are kept"

    fresh = SimpleNamespace(_context=_FakeContext())
    assert await bs.restore_state(fresh, str(state_dir)) == 1
    assert fresh._context.cookies == [cookie]


async def test_a_missing_or_broken_state_file_never_stops_the_browser(tmp_path):
    from navig.agent.tools import browser_session as bs

    ctrl = SimpleNamespace(_context=_FakeContext())
    assert await bs.restore_state(ctrl, str(tmp_path / "none")) == 0
    (tmp_path / "state.json").write_text("{not json", encoding="utf-8")
    assert await bs.restore_state(ctrl, str(tmp_path)) == 0
    assert await bs.restore_state(ctrl, None) == 0 and await bs.save_state(ctrl, None) is False
    assert ctrl._context.cookies == []


async def test_opening_a_session_never_asks_the_plugin_for_a_persistent_profile(tmp_path, monkeypatch):
    """The plugin's persistent launch has never worked; the goal browser must not use it."""
    from navig.agent.tools import browser_session as bs

    opened: list[tuple] = []

    async def fake_open(stealth, cdp_url=None, proxy=None):
        opened.append((stealth, cdp_url))
        return SimpleNamespace(_context=_FakeContext(), is_running=True)

    monkeypatch.setattr(bs, "_open_controller", fake_open)
    monkeypatch.setattr(bs, "_SESSIONS", {})
    state_dir = tmp_path / ".browser"
    await bs.save_state(SimpleNamespace(_context=_FakeContext([{"name": "sid", "value": "1"}])), str(state_dir))

    sess = await bs.get_or_open("goal-session", state_dir=str(state_dir))

    assert opened == [(False, None)]
    assert sess.controller._context.cookies == [{"name": "sid", "value": "1"}]


# ── it looks things up before it asks ────────────────────────────────────────


def test_every_goal_is_told_where_the_operators_information_is(tmp_path, monkeypatch, data_dir):
    config = tmp_path / "cfg"
    (config / "workspace").mkdir(parents=True)
    (config / "workspace" / "USER.md").write_text("# me", encoding="utf-8")
    (config / "spaces" / "company-space").mkdir(parents=True)
    (config / "spaces" / "human-space").mkdir()
    monkeypatch.setenv("NAVIG_CONFIG_DIR", str(config))

    def prompt(grant):
        return sg.build_prompt({"id": "g1", "objective": "o", "max_cycles": 3, "grant_scope": grant}, 1)

    for grant in sg.GRANTS:
        text = prompt(grant)
        assert "Look it up" in text and "before you ask" in text, grant
        assert str(config / "workspace" / "USER.md") in text, grant
        assert "company-space, human-space" in text, grant
        assert "memory_read" in text and "wiki_search" in text, grant
        assert "say where" in text, grant
    # The vault is named only to a goal that can run commands, and never as "print it".
    assert "navig vault" not in prompt("readonly") and "navig vault" not in prompt("workspace")
    full = prompt("full")
    assert "navig vault list" in full and "navig vault run -e" in full
    assert "Never put a secret in a file" in full
    assert "task_list" in full and "task_list" not in prompt("readonly")


def test_the_pointers_name_only_places_that_exist(tmp_path, monkeypatch):
    monkeypatch.setenv("NAVIG_CONFIG_DIR", str(tmp_path / "empty"))

    text = sg._sources_paragraph("readonly")

    assert "USER.md" not in text and "spaces under" not in text
    assert "memory_read" in text


def test_every_grant_can_read_notes_and_wiki_but_only_its_own_writes():
    for grant in sg.GRANTS:
        assert {"memory", "wiki"} <= set(sg.GRANT_TOOLSETS[grant]), grant
    assert sg.GRANT_WRITE_TOOLS["readonly"] == ()

# ── the report carries no secret, and the picture arrives ────────────────────


async def test_a_full_goals_report_never_carries_a_secret_it_read(tmp_path, data_dir, board, calls):
    goal = _full_goal(board)
    leaky = "**Found**\n- logged in with API_TOKEN=sk-live-abcdef1234567890\nSTATUS: CONTINUE"
    ex = BuildingExecutor(tmp_path, leaky)

    await sg.run_goal_cycle(None, goal["id"], store=board, executor=ex)

    stored = board.get_goal(goal["id"])["last_report"]
    assert "sk-live-abcdef1234567890" not in stored and "REDACTED" in stored
    assert "sk-live-abcdef1234567890" not in calls["digest"][0]["body"]


async def test_other_grants_reports_are_left_as_written(tmp_path, data_dir, board, calls):
    goal = board.create_pursuit("look", objective="watch", every="every 1 hours")
    ex = BuildingExecutor(tmp_path, "**Found**\n- the API key: is missing from the config\nSTATUS: CONTINUE")

    await sg.run_goal_cycle(None, goal["id"], store=board, executor=ex)

    assert "the API key: is missing" in board.get_goal(goal["id"])["last_report"]


class _PhotoChannel:
    def __init__(self):
        self.sent: list[tuple] = []

    async def send_photo(self, chat_id, data, caption=None, **_):
        self.sent.append((chat_id, data, caption))
        return {"ok": True}


async def test_a_cycles_newest_screenshot_is_sent_to_the_goals_chat(data_dir, monkeypatch):
    from navig.notify import telegram_routes

    folder = gw.goal_dir("g1", create=True)
    (folder / "screenshots").mkdir()
    (folder / "screenshots" / "shot-1.jpg").write_bytes(b"old")
    (folder / "screenshots" / "shot-2.jpg").write_bytes(b"new")
    monkeypatch.setattr(telegram_routes, "get_route", lambda key: None)
    monkeypatch.setattr(telegram_routes, "default_chat_id", lambda: "4242")
    channel = _PhotoChannel()
    gateway = SimpleNamespace(channels={"telegram": channel})
    goal = {"id": "g1", "title": "Site <b>"}

    sent = await sg._send_screenshot(
        gateway, goal, 3, ["index.html", "screenshots/shot-1.jpg", "screenshots/shot-2.jpg"]
    )

    assert sent is True
    assert channel.sent == [(4242, b"new", "Site &lt;b&gt; — cycle 3, what it saw")]


async def test_no_screenshot_no_channel_or_no_chat_sends_nothing(data_dir, monkeypatch):
    from navig.notify import telegram_routes

    folder = gw.goal_dir("g1", create=True)
    (folder / "screenshots").mkdir()
    (folder / "screenshots" / "shot-1.jpg").write_bytes(b"x")
    monkeypatch.setattr(telegram_routes, "get_route", lambda key: None)
    monkeypatch.setattr(telegram_routes, "default_chat_id", lambda: None)
    monkeypatch.setattr("navig.messaging.notify_operator.resolve_operator_chat_id", lambda: None)
    channel = _PhotoChannel()
    goal = {"id": "g1", "title": "Site"}

    assert await sg._send_screenshot(None, goal, 1, ["screenshots/shot-1.jpg"]) is False
    assert await sg._send_screenshot(SimpleNamespace(channels={}), goal, 1, ["screenshots/shot-1.jpg"]) is False
    with_channel = SimpleNamespace(channels={"telegram": channel})
    assert await sg._send_screenshot(with_channel, goal, 1, ["index.html"]) is False
    assert await sg._send_screenshot(with_channel, goal, 1, ["screenshots/shot-1.jpg"]) is False, "no chat"
    assert await sg._send_screenshot(with_channel, goal, 1, ["screenshots/../../x.jpg"]) is False
    assert channel.sent == []


# ── a goal on the Brain, read from a linked machine ──────────────────────────


class _LinkRequest(dict):
    """A brain-data request: `deck_brain_device` is what the deck auth sets for a linked machine."""

    def __init__(self, body, linked=True):
        super().__init__({"deck_brain_device": {"id": "neuron"}} if linked else {})
        self._body = body

    async def json(self):
        return self._body


async def test_a_linked_machine_can_list_and_read_a_brain_goals_files(data_dir, board, monkeypatch):
    import base64
    import json

    from navig.gateway.deck.routes import brain_data as routes

    goal = board.create_pursuit("site", objective="build", every="every 1 hours")
    monkeypatch.setattr("navig.store.board.get_board_store", lambda: board)
    monkeypatch.setattr(routes, "_authority_role", lambda: "")
    folder = gw.goal_dir(goal["id"], create=True)
    (folder / "index.html").write_text("<h1>hi</h1>", encoding="utf-8")
    (folder / ".browser").mkdir()
    (folder / ".browser" / "state.json").write_text('{"cookies": []}', encoding="utf-8")
    prefix = goal["id"][:6]

    listed = json.loads((await routes.handle_standing_goal_files(_LinkRequest({"goal_id": prefix}))).body)
    assert listed["data"]["goal_id"] == goal["id"]
    assert [f["path"] for f in listed["data"]["files"]] == ["index.html"]

    read = json.loads(
        (await routes.handle_standing_goal_file(_LinkRequest({"goal_id": prefix, "path": "index.html"}))).body
    )
    assert base64.b64decode(read["data"]["content_b64"]) == b"<h1>hi</h1>"

    for path in (".browser/state.json", "../../board.db", "missing.html"):
        refused = await routes.handle_standing_goal_file(_LinkRequest({"goal_id": prefix, "path": path}))
        assert refused.status == 404, path
    unknown = await routes.handle_standing_goal_files(_LinkRequest({"goal_id": "nope"}))
    assert unknown.status == 200 and json.loads(unknown.body) == {"ok": True, "data": None}, (
        "an unknown goal is 'none', not a 404 the client reads as an old Brain"
    )
    # Not a linked machine and not the local desktop: nothing is served.
    stranger = await routes.handle_standing_goal_files(_LinkRequest({"goal_id": prefix}, linked=False))
    assert stranger.status == 403


def test_cli_open_copies_a_brain_goals_files_here_and_drops_a_path_that_escapes(
    tmp_path, data_dir, board, calls, monkeypatch
):
    from typer.testing import CliRunner

    from navig.commands import goal as cli

    monkeypatch.setattr(cli, "_store", lambda: board)   # no such goal on this machine
    monkeypatch.setenv("NAVIG_CACHE_DIR", str(tmp_path / "cache"))
    served = {"index.html": b"<h1>from the brain</h1>", "../../evil.txt": b"x"}

    def brain(goal_id, path=""):
        if path:
            return served[path]
        return {
            "goal_id": "abc123def456",
            "files": [{"path": p, "size": len(b), "modified": "2026-12-10T14:00:00Z"} for p, b in served.items()],
            "main_page": "index.html",
            "last_cycle": ["index.html"],
        }

    monkeypatch.setattr(cli, "_brain_files", brain)
    run = CliRunner().invoke

    listed = run(cli.goal_app, ["files", "abc123"])
    assert listed.exit_code == 0 and "the brain" in listed.output
    opened = run(cli.goal_app, ["open", "abc123", "--no-browser"])

    assert opened.exit_code == 0, opened.output
    from navig.platform import paths

    root = paths.cache_dir() / "goal-preview" / "abc123def456"
    assert (root / "index.html").read_bytes() == b"<h1>from the brain</h1>"
    assert not (tmp_path / "evil.txt").exists() and not (root.parent.parent / "evil.txt").exists()


def test_cli_says_so_when_neither_this_machine_nor_the_brain_has_the_goal(board, calls, monkeypatch):
    from typer.testing import CliRunner

    from navig.commands import goal as cli

    monkeypatch.setattr(cli, "_store", lambda: board)
    monkeypatch.setattr(cli, "_brain_files", lambda goal_id, path="": None)

    missing = CliRunner().invoke(cli.goal_app, ["files", "nope"])

    assert missing.exit_code == 1 and "no standing goal matches" in missing.output


# ── removing a build goal ────────────────────────────────────────────────────


def test_removing_a_goal_keeps_its_folder_and_says_where_unless_asked(data_dir, board, calls, monkeypatch):
    from typer.testing import CliRunner

    from navig.commands import goal as cli

    monkeypatch.setattr(cli, "_store", lambda: board)
    monkeypatch.setattr(cli, "_brain_files", lambda goal_id, path="": None)

    missing = CliRunner().invoke(cli.goal_app, ["files", "nope"])

    assert missing.exit_code == 1 and "no standing goal matches" in missing.output

    monkeypatch.setenv("COLUMNS", "200")
    run = CliRunner().invoke
    kept = _full_goal(board)
    gone = _full_goal(board)
    for goal in (kept, gone):
        folder = gw.goal_dir(goal["id"], create=True)
        (folder / "index.html").write_text("<h1>hi</h1>", encoding="utf-8")
        (folder / ".browser").mkdir()
        (folder / ".browser" / "state.json").write_text("{}", encoding="utf-8")

    quiet = run(cli.goal_app, ["remove", kept["id"], "--yes"])
    assert quiet.exit_code == 0 and "is kept (1 file(s))" in quiet.output and "--files" in quiet.output
    assert (gw.goal_dir(kept["id"]) / "index.html").exists(), "a removed goal's work is not deleted unasked"

    purged = run(cli.goal_app, ["remove", gone["id"], "--yes", "--files"])
    assert purged.exit_code == 0 and "deleted its folder" in purged.output
    assert not gw.goal_dir(gone["id"]).exists()
    assert board.get_goal(kept["id"]) is None and board.get_goal(gone["id"]) is None


def test_removing_a_goal_that_built_nothing_says_nothing_about_a_folder(data_dir, board, calls, monkeypatch):
    from typer.testing import CliRunner

    from navig.commands import goal as cli

    monkeypatch.setattr(cli, "_store", lambda: board)
    goal = board.create_pursuit("look", objective="watch", every="every 1 hours")

    removed = CliRunner().invoke(cli.goal_app, ["remove", goal["id"], "--yes", "--files"])

    assert removed.exit_code == 0 and "folder" not in removed.output


def test_the_card_says_where_a_build_goals_files_are_and_how_to_open_them(data_dir):
    from navig.telegram import goal_cards

    goal = {"id": "g1", "grant_scope": "full"}
    assert "its files" not in goal_cards._footer(goal, None), "nothing built yet, nothing to point at"

    folder = gw.goal_dir("g1", create=True)
    footer = goal_cards._footer(goal, "r1234567890")

    assert f"its files: {folder}" in footer and "open: navig goal open g1" in footer


# ── a manual run goes to the daemon, and an inline one is still audited ──────


def test_a_live_daemon_is_reachable_though_its_status_is_not_an_envelope(tmp_path, monkeypatch):
    """`/api/deck/status` answers a bare object; the probe demanded `{"ok": true}`."""
    import http.server
    import json
    import threading

    from navig.scheduler import habit_store

    class Status(http.server.BaseHTTPRequestHandler):
        body = b'{"avatar_state": "learning", "uptime": "1h"}'

        def do_GET(self):  # noqa: N802 — the base class's name
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(type(self).body)

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Status)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        monkeypatch.setattr(habit_store, "_gateway_url", lambda: f"http://127.0.0.1:{server.server_port}")
        assert habit_store.daemon_reachable() is True
        Status.body = b"not json"
        assert habit_store.daemon_reachable() is False
    finally:
        server.shutdown()
        server.server_close()
    assert habit_store.daemon_reachable() is False, "nothing listening"
    monkeypatch.setattr(habit_store, "_gateway_url", lambda: None)
    assert habit_store.daemon_reachable() is False
    assert json.loads(b"{}") == {}


async def test_a_cycle_run_outside_the_gateway_still_leaves_its_audit_lines(tmp_path, monkeypatch):
    import json

    from navig.gateway import audit_log as audit_mod

    path = tmp_path / "audit.jsonl"
    monkeypatch.setattr(audit_mod, "_default_path", lambda: path)
    monkeypatch.setattr(ap, "_bound_audit_log", None)
    monkeypatch.delenv("NAVIG_ALLOW_ALL_COMMANDS", raising=False)

    with ap.mission_grant(FULL):
        denial = await ap.gate_agent_tool_call("write_file", parameters={"path": "index.html", "content": "x"})
    ap.audit_auto_approval("bash_exec", enabled_by="nobody", parameters={})   # no mission: nothing written

    assert denial is None
    lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 1
    assert lines[0]["action"] == "tool.execute.write_file" and "full grant" in json.dumps(lines[0])


async def test_with_no_route_the_screenshot_goes_to_the_operators_direct_message(data_dir, monkeypatch):
    """The brain has no goal_digest route and no target setting: the card goes to the DM.

    The first live run found the picture sender giving up there in silence.
    """
    from navig.notify import telegram_routes

    folder = gw.goal_dir("g1", create=True)
    (folder / "screenshots").mkdir()
    (folder / "screenshots" / "shot-1.jpg").write_bytes(b"jpg")
    monkeypatch.setattr(telegram_routes, "get_route", lambda key: None)
    monkeypatch.setattr(telegram_routes, "default_chat_id", lambda: None)
    monkeypatch.setattr("navig.messaging.notify_operator.resolve_operator_chat_id", lambda: "777")
    channel = _PhotoChannel()

    sent = await sg._send_screenshot(
        SimpleNamespace(channels={"telegram": channel}), {"id": "g1", "title": "Site"}, 1, ["screenshots/shot-1.jpg"]
    )

    assert sent is True and channel.sent[0][0] == 777 and channel.sent[0][1] == b"jpg"


async def test_the_log_says_whether_the_picture_went_out(data_dir, monkeypatch, caplog):
    import logging

    from navig.notify import telegram_routes

    folder = gw.goal_dir("g1", create=True)
    (folder / "screenshots").mkdir()
    (folder / "screenshots" / "shot-1.jpg").write_bytes(b"jpg")
    monkeypatch.setattr(telegram_routes, "get_route", lambda key: None)
    monkeypatch.setattr(telegram_routes, "default_chat_id", lambda: "777")
    goal, built = {"id": "g1", "title": "Site"}, ["screenshots/shot-1.jpg"]

    class Refuses(_PhotoChannel):
        async def send_photo(self, *args, **kwargs):
            return None

    with caplog.at_level(logging.INFO, logger=sg.logger.name):
        assert await sg._send_screenshot(SimpleNamespace(channels={"telegram": _PhotoChannel()}), goal, 2, built)
        assert not await sg._send_screenshot(SimpleNamespace(channels={"telegram": Refuses()}), goal, 2, built)
        assert not await sg._send_screenshot(None, goal, 2, built)

    text = caplog.text
    assert "cycle 2 screenshot sent (screenshots/shot-1.jpg)" in text
    assert "did not take the cycle 2 screenshot" in text
    assert "no Telegram channel here" in text


# ── a link the operator can open from a phone ────────────────────────────────


@pytest.fixture
def share_config(monkeypatch):
    """A deck key and a public edge address, as the brain has them."""
    values = {"deck.api_key": "k" * 32, "cloud.lighthouse_url": "https://edge.example", "goals.share_links": None}
    monkeypatch.setattr(
        "navig.config.get_config_manager", lambda: SimpleNamespace(get=lambda key, default=None: values.get(key, default))
    )
    return values


def test_a_share_link_opens_one_goal_until_it_expires(data_dir, share_config):
    now = 1_800_000_000
    token = gw.share_token("goalA", now=now)

    assert gw.check_share_token("goalA", token, now=now + 60)
    assert not gw.check_share_token("goalB", token, now=now + 60), "a link opens ONE goal"
    assert not gw.check_share_token("goalA", token, now=now + gw.SHARE_TTL_SECONDS + 1), "and it expires"
    expiry, sig = token.split(".")
    assert not gw.check_share_token("goalA", f"{int(expiry) + 999}.{sig}", now=now), "the expiry is signed"
    assert not gw.check_share_token("goalA", f"{expiry}.{'0' * 40}", now=now)
    for junk in ("", "abc", f"{expiry}", f"{expiry}.{sig}x", "../../x"):
        assert not gw.check_share_token("goalA", junk, now=now), junk


def test_rotating_the_deck_key_or_switching_links_off_kills_every_link(data_dir, share_config):
    token = gw.share_token("goalA")
    assert gw.check_share_token("goalA", token)

    share_config["deck.api_key"] = "z" * 32
    assert not gw.check_share_token("goalA", token)

    share_config["deck.api_key"] = "k" * 32
    share_config["goals.share_links"] = "false"   # `navig config set` stores the string
    assert not gw.check_share_token("goalA", token)
    assert gw.share_token("goalA") == "" and gw.share_url("goalA") == ""

    share_config["goals.share_links"] = None
    share_config["deck.api_key"] = ""
    assert gw.share_token("goalA") == "", "no key, no links"


def test_the_link_needs_a_page_and_a_public_https_address(data_dir, share_config):
    assert gw.share_url("goalA") == "", "nothing built, nothing to link"
    folder = gw.goal_dir("goalA", create=True)
    (folder / "index.html").write_text("<h1>hi</h1>", encoding="utf-8")

    url = gw.share_url("goalA")
    import hashlib

    tenant = hashlib.sha256(("k" * 32).encode()).hexdigest()
    assert url.startswith(f"https://edge.example/os/{tenant}/api/deck/board/goals/goalA/view/")
    assert url.endswith("/index.html") and "k" * 32 not in url, "the deck key itself is never in a link"

    share_config["cloud.lighthouse_url"] = "http://192.0.2.10:8789"
    assert gw.share_url("goalA") == "", "never a link over plain http"
    share_config["cloud.lighthouse_url"] = ""
    assert gw.share_url("goalA") == ""


async def test_the_view_route_serves_only_with_a_valid_link_and_sandboxes_the_page(data_dir, share_config):
    from navig.gateway.deck.routes import board as routes

    folder = gw.goal_dir("goalA", create=True)
    (folder / "index.html").write_text("<h1>hi</h1>", encoding="utf-8")
    (folder / ".browser").mkdir()
    (folder / ".browser" / "state.json").write_text("{}", encoding="utf-8")
    (data_dir / "secret.txt").write_text("s", encoding="utf-8")
    token = gw.share_token("goalA")

    def request(**match):
        return SimpleNamespace(match_info=match)

    served = await routes.handle_board_goal_view(request(id="goalA", token=token, path="index.html"))
    assert gw.Path(served._path) == (folder / "index.html").resolve()
    assert served.headers["Content-Security-Policy"].startswith("sandbox")
    assert "allow-same-origin" not in served.headers["Content-Security-Policy"]
    assert served.headers["Cache-Control"] == "private, no-store"

    refusals = [
        request(id="goalA", token="1.2", path="index.html"),
        request(id="goalB", token=token, path="index.html"),
        request(id="goalA", token=token, path="../secret.txt"),
        request(id="goalA", token=token, path=".browser/state.json"),
        request(id="goalA", token=token, path="missing.html"),
        request(id="../x", token=token, path="index.html"),
    ]
    answers = [await routes.handle_board_goal_view(r) for r in refusals]
    assert {a.status for a in answers} == {404}
    assert len({a.text for a in answers}) == 1, "every refusal reads the same"


def test_the_auth_middleware_lets_through_only_the_shape_of_a_signed_link():
    from navig.gateway.deck import auth

    token = "1800000000." + "a" * 40
    ok = f"/api/deck/board/goals/goalA/view/{token}/index.html"
    assert auth._SIGNED_GOAL_VIEW.match(ok)
    for path in (
        "/api/deck/board/goals/goalA/files/index.html",       # the authenticated twin
        "/api/deck/board/goals/goalA/view/nope/index.html",
        f"/api/deck/board/goals/goalA/view/{token}/",          # no file
        f"/api/deck/board/goals/../x/view/{token}/index.html",
        f"/api/deck/board/view/{token}/index.html",
        f"/api/deck/tasks/view/{token}/index.html",
    ):
        assert not auth._SIGNED_GOAL_VIEW.match(path), path


def test_the_card_carries_the_link_and_falls_back_to_the_folder(data_dir, share_config):
    from navig.telegram import goal_cards

    folder = gw.goal_dir("goalA", create=True)
    (folder / "index.html").write_text("<h1>hi</h1>", encoding="utf-8")
    goal = {"id": "goalA", "grant_scope": "full"}

    footer = goal_cards._footer(goal, None)
    assert "view it: https://edge.example/os/" in footer and "/api/deck/board/goals/goalA/view/" in footer

    share_config["goals.share_links"] = False
    footer = goal_cards._footer(goal, None)
    assert "view it" not in footer and f"its files: {folder}" in footer


def test_cli_link_prints_the_link_or_says_why_not(data_dir, board, calls, share_config, monkeypatch):
    from typer.testing import CliRunner

    from navig.commands import goal as cli

    monkeypatch.setattr(cli, "_store", lambda: board)
    monkeypatch.setenv("COLUMNS", "300")
    goal = _full_goal(board)
    run = CliRunner().invoke

    assert run(cli.goal_app, ["link", goal["id"]]).exit_code == 1, "no page yet"
    (gw.goal_dir(goal["id"], create=True) / "index.html").write_text("<h1>hi</h1>", encoding="utf-8")

    linked = run(cli.goal_app, ["link", goal["id"]])
    assert linked.exit_code == 0 and f"/goals/{goal['id']}/view/" in linked.output.replace("\n", "")
    share_config["cloud.lighthouse_url"] = ""
    assert run(cli.goal_app, ["link", goal["id"]]).exit_code == 1


def test_the_keyless_tenant_path_reaches_only_a_signed_goal_view_without_a_bearer(data_dir, share_config):
    """The edge forwards `/os/<tenant>/api/deck/…` untouched; the brain decides.

    Without a Bearer it used to rewrite nothing. Now exactly one shape gets through,
    and what the link the card carries actually resolves to is checked end to end.
    """
    from urllib.parse import urlsplit

    from navig.cloud import uplink

    tenant = "a" * 64
    token = "1800000000." + "b" * 40
    view = f"/api/deck/board/goals/goalA/view/{token}/index.html"

    assert uplink._rewrite_os_path(f"/os/{tenant}{view}", {}) == view
    for rest in (
        "/api/deck/board",                                         # the deck API itself
        "/api/deck/board/goals/goalA/files/index.html",            # the authenticated twin
        f"/api/deck/board/goals/goalA/view/{token}/",              # no file
        f"/api/deck/board/goals/goalA/view/{token}/a/../../../x",  # dot segments
        f"/api/deck/board/goals/goalA/view/{token}/%2e%2e/x",      # encoded dot segments
        f"/api/deck/board/goals/goalA/view/{token}/index.html?x=1",
        "/api/deck/board/goals/goalA/view/nope/index.html",
        f"/api/events/view/{token}/index.html",
    ):
        path = f"/os/{tenant}{rest}"
        assert uplink._rewrite_os_path(path, {}) == path, rest
    # With a Bearer the deck API is reachable as before (deck auth then checks it).
    assert uplink._rewrite_os_path(f"/os/{tenant}/api/deck/board", {"Authorization": "Bearer x"}) == "/api/deck/board"

    folder = gw.goal_dir("goalA", create=True)
    (folder / "index.html").write_text("<h1>hi</h1>", encoding="utf-8")
    public = urlsplit(gw.share_url("goalA")).path
    inner = uplink._rewrite_os_path(public, {})
    assert inner.startswith("/api/deck/board/goals/goalA/view/") and inner.endswith("/index.html")
    from navig.gateway.deck import auth

    assert auth._SIGNED_GOAL_VIEW.match(inner), "what the uplink lets in is what deck auth lets through"
    assert gw.check_share_token("goalA", inner.split("/view/")[1].split("/")[0])


def test_show_and_files_say_where_the_work_is_and_print_the_link(data_dir, board, calls, share_config, monkeypatch):
    from typer.testing import CliRunner

    from navig.commands import goal as cli

    monkeypatch.setattr(cli, "_store", lambda: board)
    monkeypatch.setenv("COLUMNS", "400")
    goal = _full_goal(board)
    plain = board.create_pursuit("look", objective="watch", every="every 1 hours")
    run = CliRunner().invoke
    assert "Built" not in run(cli.goal_app, ["show", plain["id"]]).output

    folder = gw.goal_dir(goal["id"], create=True)
    (folder / "index.html").write_text("<h1>hi</h1>", encoding="utf-8")

    shown = run(cli.goal_app, ["show", goal["id"]]).output.replace("\n", "")
    assert "1 file(s)" in shown and "View it" in shown and f"/goals/{goal['id']}/view/" in shown
    listed = run(cli.goal_app, ["files", goal["id"]]).output.replace("\n", "")
    assert "view it from any device" in listed and f"/goals/{goal['id']}/view/" in listed


def test_an_unfilled_profile_template_is_skipped_and_the_operators_own_note_is_named(
    tmp_path, monkeypatch
):
    """The brain's USER.md was the stock template; the real note sat four folders deep."""
    config = tmp_path / "cfg"
    (config / "workspace").mkdir(parents=True)
    (config / "workspace" / "USER.md").write_text(
        "# User Profile\n- **Name**: (Your name here)\n", encoding="utf-8"
    )
    identity = config / "spaces" / "human-space" / "ops" / "06-identity"
    identity.mkdir(parents=True)
    (identity / "who-i-am.md").write_text("# Who I am", encoding="utf-8")
    (identity / "who-i-am.ru.md").write_text("# Кто я", encoding="utf-8")
    (identity / "notes.md").write_text("x", encoding="utf-8")
    hidden = config / "spaces" / "human-space" / ".git"
    hidden.mkdir()
    (hidden / "profile.md").write_text("x", encoding="utf-8")
    monkeypatch.setenv("NAVIG_CONFIG_DIR", str(config))

    text = sg._sources_paragraph("readonly")

    assert "USER.md" not in text
    assert str(identity / "who-i-am.md") in text and str(identity / "who-i-am.ru.md") in text
    assert "notes.md" not in text and ".git" not in text
    assert "in their own words" in text and "first." in text

    (config / "workspace" / "USER.md").write_text("# User Profile\n- **Name**: Sam\n", encoding="utf-8")
    text = sg._sources_paragraph("readonly")
    assert str(config / "workspace" / "USER.md") in text and str(identity / "who-i-am.md") in text
