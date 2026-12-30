"""The medicine inventory store and ``navig body meds``. All entries are invented."""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from navig.commands.body import body_app
from navig.spaces import med_inventory as mi

runner = CliRunner()
TODAY = date(2030, 6, 15)

ENTRY = {
    "id": "examplol-10-mg",
    "brand": "Fakebrand",
    "ingredient": "Examplol",
    "strength": "10 mg",
    "for": ["sneezing"],
    "dose": "as printed on the box",
    "expiry": "2099-01",
    "quantity": 5,
    "unit": "tablets",
    "warnings": ["invented [warning]"],
    "custom_field": {"nested": [1, "é"]},
}


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setenv("NAVIG_DATA_DIR", str(tmp_path / "navig-data"))
    monkeypatch.setenv("NAVIG_INVOCATION_CWD", str(tmp_path))
    monkeypatch.setenv("COLUMNS", "120")
    monkeypatch.setattr("navig.spaces.relations.registered_spaces", dict)


def _write(path: Path, items) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(
        (json.dumps(items, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    )
    return path


@pytest.fixture
def inventory(tmp_path) -> Path:
    return _write(tmp_path / "health" / "pharmacy" / "data" / "inventory.json", [ENTRY])


def _run(*args: str):
    return runner.invoke(body_app, ["meds", *args])


def _json(*args: str) -> dict:
    result = _run(*args, "--json")
    assert result.exit_code == 0, result.output
    return json.loads(result.output)


# ── storage ──────────────────────────────────────────────────────────────────


def test_round_trip_is_byte_stable(inventory):
    before = inventory.read_bytes()
    mi.write_inventory(inventory, mi.read_inventory(inventory))
    assert inventory.read_bytes() == before


def test_unknown_fields_survive_every_change(inventory):
    mi.add_item(inventory, {"brand": "Otherfake"})
    mi.use_item(inventory, ENTRY["id"], 2)
    mi.remove_item(inventory, "otherfake")
    assert mi.read_inventory(inventory) == [{**ENTRY, "quantity": 3}]


@pytest.mark.parametrize(
    "content", [b"[ broken", b'{"id": "x"}', b'["text"]', b"\xff\xfe\x00"]
)
def test_unreadable_file_is_never_overwritten(inventory, content):
    inventory.write_bytes(content)
    for change in (
        lambda: mi.add_item(inventory, {"brand": "Otherfake"}),
        lambda: mi.use_item(inventory, "x"),
        lambda: mi.remove_item(inventory, "x"),
        lambda: mi.write_inventory(inventory, []),
    ):
        with pytest.raises(mi.InventoryReadError):
            change()
    assert inventory.read_bytes() == content


def test_read_oserror_raises(inventory, monkeypatch):
    def _locked_file(*_a, **_k):
        raise PermissionError("locked")

    monkeypatch.setattr("navig.core.yaml_io.read_text_retrying", _locked_file)
    before = inventory.read_bytes()
    with pytest.raises(mi.InventoryReadError):
        mi.add_item(inventory, {"brand": "Otherfake"})
    assert inventory.read_bytes() == before


def test_write_refuses_to_shrink_by_accident(inventory):
    with pytest.raises(mi.InventoryReadError):
        mi.write_inventory(inventory, [])


@pytest.mark.parametrize(
    ("expiry", "state", "days"),
    [
        ((TODAY - timedelta(days=1)).isoformat(), "expired", -1),
        (TODAY.isoformat(), "soon", 0),
        ((TODAY + timedelta(days=90)).isoformat(), "soon", 90),
        ((TODAY + timedelta(days=91)).isoformat(), "ok", 91),
        ("2030-06", "soon", 15),
        ("2030", "ok", 199),
        ("", "unknown", None),
        ("soon-ish", "unknown", None),
    ],
)
def test_expiry_bands(expiry, state, days):
    assert mi.expiry_status({"expiry": expiry}, today=TODAY) == {
        "state": state,
        "days": days,
    }


def test_overflowing_date_rolls_forward():
    assert mi.parse_expiry("2030-02-30") == date(2030, 3, 2)
    assert mi.parse_expiry("2030-13") == date(2031, 1, 31)


def test_search_scores_tags_names_and_synonyms(inventory):
    synonyms = {"sneezing": ["runny nose"]}
    hits = mi.search(mi.read_inventory(inventory), "a runny nose", synonyms=synonyms)
    assert [(h["item"]["id"], h["score"]) for h in hits] == [(ENTRY["id"], 2)]
    assert mi.search([ENTRY], "fakebr")[0]["score"] == 1
    assert mi.search([ENTRY], "zz") == []


def test_ids_stay_unique():
    item = {"ingredient": "Examplol", "strength": "10 mg"}
    assert mi.make_id(item, [ENTRY]) == "examplol-10-mg-2"


def test_use_stops_at_zero_and_refuses_unknown_stock(inventory):
    assert mi.use_item(inventory, ENTRY["id"], 99)["quantity"] == 0
    added = mi.add_item(inventory, {"brand": "Nocount"})
    with pytest.raises(mi.InventoryError):
        mi.use_item(inventory, added["id"])


# ── locating ─────────────────────────────────────────────────────────────────


def test_resolution_order(tmp_path, monkeypatch, inventory):
    active = tmp_path / "active"
    active_file = _write(active / "pharmacy" / "data" / "inventory.json", [])
    monkeypatch.setattr("navig.spaces.active.get_active_working_dir", lambda: active)
    other = tmp_path / "other"
    other_file = _write(other / "pharmacy" / "data" / "inventory.json", [])

    assert mi.inventory_path(str(other)) == other_file.resolve()
    assert mi.inventory_path() == inventory
    monkeypatch.setenv("NAVIG_INVOCATION_CWD", str(tmp_path / "navig-data"))
    assert mi.inventory_path() == active_file


def test_another_active_space_still_finds_the_one_inventory(tmp_path, monkeypatch):
    """With an unrelated space active, the cabinet looked empty and `add` began a second one."""
    active = tmp_path / "work"
    active.mkdir()
    human = tmp_path / "human"
    path = _write(human / "health" / "pharmacy" / "data" / "inventory.json", [ENTRY])
    spaces = {"work": active, "human": human, "human-alias": human}
    monkeypatch.setattr("navig.spaces.active.get_active_working_dir", lambda: active)
    monkeypatch.setattr("navig.spaces.relations.registered_spaces", lambda: spaces)

    assert mi.inventory_path() == path
    assert _run("add", "--name", "Examplebrand").exit_code == 0
    assert len(mi.read_inventory(path)) == 2
    assert not list(active.rglob("*"))

    # A second cabinet makes the choice ambiguous: refuse, and name both.
    _write(tmp_path / "clinic" / "pharmacy" / "data" / "inventory.json", [ENTRY])
    spaces["clinic"] = tmp_path / "clinic"
    with pytest.raises(mi.InventoryError, match="clinic, human.*--space"):
        mi.inventory_path()

    # The active space's own cabinet still wins.
    own = _write(active / "pharmacy" / "data" / "inventory.json", [])
    assert mi.inventory_path() == own


def test_no_inventory_anywhere_starts_one_in_the_active_space(tmp_path, monkeypatch):
    active = tmp_path / "work"
    active.mkdir()
    monkeypatch.setattr("navig.spaces.active.get_active_working_dir", lambda: active)
    assert mi.inventory_path() == active / "pharmacy" / "data" / "inventory.json"


def test_new_inventory_goes_under_health_and_bad_space_is_refused(tmp_path):
    (tmp_path / "space" / "health").mkdir(parents=True)
    expected = tmp_path / "space" / "health" / "pharmacy" / "data" / "inventory.json"
    assert mi.inventory_path(str(tmp_path / "space")) == expected.resolve()
    with pytest.raises(mi.InventoryError):
        mi.inventory_path("no-such-space")


# ── CLI ──────────────────────────────────────────────────────────────────────


def test_cli_read_commands(inventory):
    for args in (
        ["list"],
        ["ls"],
        ["find", "sneezing"],
        ["search", "Fakebrand"],
        ["info", ENTRY["id"]],
        ["expiring", "--days", "99999"],
        ["stats"],
    ):
        result = _run(*args)
        assert result.exit_code == 0, (args, result.output)
    assert "not medical advice" in _run("find", "sneezing").output
    assert "not medical advice" in _run("info", ENTRY["id"]).output
    assert "[warning]" in _run("info", ENTRY["id"]).output
    assert _json("list")["items"][0]["item"] == ENTRY
    assert _json("find", "sneezing")["matches"][0]["item"]["id"] == ENTRY["id"]
    assert _json("info", ENTRY["id"])["status"]["state"] == "ok"
    assert _json("stats")["total"] == 1
    assert _json("expiring")["items"] == []


def test_cli_find_separates_expired(inventory):
    _write(inventory, [{**ENTRY, "expiry": "2000-01"}])
    data = _json("find", "sneezing")
    assert data["matches"] == []
    assert data["expired"][0]["item"]["id"] == ENTRY["id"]
    assert "EXPIRED" in _run("find", "sneezing").output


def test_cli_add_use_remove(inventory):
    added = _json(
        "add", "--name", "Otherfake", "--for", "itch, rash", "--qty", "3", "--loc", "shelf"
    )["item"]
    assert (added["id"], added["for"], added["quantity"], added["location"]) == (
        "otherfake",
        ["itch", "rash"],
        3,
        "shelf",
    )
    assert _json("use", "otherfake", "--qty", "2")["item"]["quantity"] == 1
    assert _json("remove", "otherfake")["removed"][0]["brand"] == "Otherfake"
    assert _run("add", "--name", "Third").exit_code == 0
    assert _run("rm", "third").exit_code == 0
    assert mi.read_inventory(inventory) == [ENTRY]


@pytest.mark.parametrize(
    "args",
    [
        ["add"],
        ["add", "--name", "X", "--expiry", "03/2030"],
        ["add", "--name", "X", "--qty", "-1"],
        ["add", "--name", "X", "--id", ENTRY["id"]],
        ["use", "missing"],
        ["use", ENTRY["id"], "--qty", "0"],
        ["remove", "missing"],
        ["info", "missing"],
    ],
)
def test_cli_refusals_write_nothing(inventory, args):
    before = inventory.read_bytes()
    result = _run(*args, "--json")
    assert result.exit_code == 1, result.output
    assert json.loads(result.output)["ok"] is False
    assert inventory.read_bytes() == before


def test_cli_reports_a_corrupt_file(inventory):
    inventory.write_text("[ broken", encoding="utf-8")
    result = _run("list", "--json")
    assert result.exit_code == 1
    assert "not valid JSON" in json.loads(result.output)["error"]


def test_a_space_is_found_by_its_name(tmp_path, monkeypatch):
    (tmp_path / "health").mkdir()
    monkeypatch.setattr("navig.spaces.relations.registered_spaces", lambda: {"human": tmp_path})
    assert mi.inventory_path("human") == tmp_path / "health" / "pharmacy" / "data" / "inventory.json"
    with pytest.raises(mi.InventoryError):
        mi.inventory_path("humn")
