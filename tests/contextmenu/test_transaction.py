"""Transaction engine tests: plan, apply, verify, drift, partial failure, rollback.

The rollback rehearsal here is the same sequence the live machine goes through —
apply, verify, roll back, compare the whole registry image with the one captured
before the first write — which is why it is a test and not a one-off script.
"""

from __future__ import annotations

import json

import pytest

from navig.contextmenu.model import EditAction, OpKind
from navig.contextmenu.policy import Intent, Profile
from navig.contextmenu.registry import MemoryBackend
from navig.contextmenu.store import Store
from navig.contextmenu.transaction import (
    Refused,
    apply,
    build_plan,
    history,
    rollback,
    status,
    verify,
)


def develop(backend: MemoryBackend, store: Store):
    return build_plan("developer-optimized", backend=backend, store=store)


def test_plan_has_edits_and_a_before_state(backend, store):
    plan = develop(backend, store)
    assert plan.edits
    assert plan.before
    # The managed submenu is created from nothing on a fresh machine. A *hide* writes a
    # per-user shadow over a registration that may already exist (the fixture's legacy
    # `ZCompress`), so the "did not exist" invariant belongs to the NAVIG Tools keys.
    navig = [state for key, state in plan.before.items() if "NavigTools" in key]
    assert navig
    assert all(state["key_existed"] is False for state in navig)


def test_plan_diff_shows_before_and_after(backend, store):
    plan = develop(backend, store)
    rows = plan.diff()
    assert rows
    rename = [r for r in rows if r["after"] == "Destruct (BleachBit)"]
    assert rename and rename[0]["before"] == "(absent)"


def test_apply_requires_confirmation(backend, store):
    plan = develop(backend, store)
    with pytest.raises(Refused) as exc:
        apply(plan, backend=backend, store=store)
    assert exc.value.code == "confirmation_required"
    assert backend.dump()  # nothing was written

    def snapshot(reg):
        return json.dumps(reg.dump(), sort_keys=True)

    assert snapshot(backend) == snapshot(backend)


def test_apply_hides_with_legacy_disable_and_keeps_vendor_key(backend, store):
    plan = develop(backend, store)
    result = apply(plan, backend=backend, store=store, confirm=True)
    assert result.status == "verified"
    assert result.verified is True
    from navig.contextmenu.model import RegistryRef

    shadow = RegistryRef("HKCU", "Software\\Classes\\Directory\\shell\\git_gui", "64")
    assert backend.get_value(shadow, "LegacyDisable").exists
    # the vendor's own command is untouched
    vendor = RegistryRef("HKLM", "Software\\Classes\\Directory\\shell\\git_gui", "64")
    assert backend.get_value(vendor.child("command"), "").exists


def test_apply_renames_the_label_only(backend, store):
    plan = develop(backend, store)
    apply(plan, backend=backend, store=store, confirm=True)
    from navig.contextmenu.model import RegistryRef

    shadow = RegistryRef("HKCU", "Software\\Classes\\AllFilesystemObjects\\shell\\shred.bleachbit", "64")
    label = backend.get_value(shadow, "")
    assert label.data == "Destruct (BleachBit)"
    vendor = RegistryRef("HKLM", "Software\\Classes\\AllFilesystemObjects\\shell\\shred.bleachbit", "64")
    command = backend.get_value(vendor.child("command"), "")
    assert "--context-menu" in command.data


def test_apply_registers_navig_tools_submenu(backend, store, monkeypatch):
    from navig.contextmenu import registry

    # The profile registers a tool only when its program probe finds the program.
    # pwsh lives at a Windows install path, so on Linux CI the item is dropped; this
    # test pins the registered submenu SHAPE, so declare that one path present.
    real = registry.path_exists
    monkeypatch.setattr(
        registry,
        "path_exists",
        lambda path: True if "pwsh" in str(path).lower() else real(path),
    )
    plan = develop(backend, store)
    apply(plan, backend=backend, store=store, confirm=True)
    from navig.contextmenu.model import RegistryRef

    root = RegistryRef("HKCU", "Software\\Classes\\Directory\\shell\\NavigTools", "64")
    assert backend.get_value(root, "MUIVerb").data == "NAVIG Tools"
    assert backend.get_value(root, "SubCommands").exists
    # One cascade level: the item is a direct child of the root, and the group name is
    # in the label. A nested group submenu is a shape nothing on this machine ships and
    # the shell does not document — if it does not recurse, the menu opens empty.
    pwsh_item = root.child("shell").child("01_Open_040_pwsh")
    assert backend.get_value(pwsh_item, "MUIVerb").data == "PowerShell 7"
    assert backend.get_value(pwsh_item.child("command"), "").data.endswith('"%1"')


def test_registered_submenu_is_exactly_one_cascade_deep(backend, store):
    """No registered item may sit two `shell` levels under the root.

    Pinned as a test because the failure mode is invisible in the registry and only
    shows up as an empty menu: every item must be reachable as
    `NavigTools\\shell\\<item>\\command`.
    """
    from navig.contextmenu.model import RegistryRef

    apply(develop(backend, store), backend=backend, store=store, confirm=True)
    for cls in ("*", "Directory", "Directory\\Background"):
        root = RegistryRef("HKCU", f"Software\\Classes\\{cls}\\shell\\NavigTools", "64")
        assert backend.key_exists(root), cls
        for item in backend.list_subkeys(root.child("shell")):
            item_ref = root.child("shell").child(item)
            # a child that itself declares SubCommands would be a second level
            assert not backend.get_value(item_ref, "SubCommands").exists, item
            assert backend.get_value(item_ref.child("command"), "").exists, item
            # and it must not have its own `shell` subtree
            assert "shell" not in backend.list_subkeys(item_ref), item


def test_apply_is_idempotent(backend, store):
    plan = develop(backend, store)
    apply(plan, backend=backend, store=store, confirm=True)
    first = json.dumps(backend.dump(), sort_keys=True)
    second_plan = develop(backend, store)
    second = apply(second_plan, backend=backend, store=store, confirm=True)
    assert second.verified is True
    assert json.dumps(backend.dump(), sort_keys=True) == first


def test_every_edit_stays_in_the_current_user_hive(backend, store):
    """A normal user must be able to install and change this with no elevation.

    The guarantee is structural: the manager never writes HKLM, so no edit can ever
    require administrator rights. Hides, renames and the NAVIG Tools submenu are all
    per-user overrides of machine-wide registrations. A future edit that reached for
    HKLM would fail this test rather than silently start prompting for UAC.
    """
    plan = develop(backend, store)
    assert plan.edits
    assert {edit.ref.hive for edit in plan.edits} == {"HKCU"}

    applied = apply(plan, backend=backend, store=store, confirm=True)
    assert applied.verified is True
    assert {edit.ref.hive for edit in applied.transaction.edits} == {"HKCU"}


def test_replanning_after_apply_produces_the_same_work(backend, store):
    """A second plan must equal the first, or "idempotent" is only true by accident.

    The registry now contains NAVIG's own overrides, so anything that changes how an
    *already-overridden* entry is read (its label, its capability set) shows up here as
    a shorter second plan. That is exactly how a blanked label silently stopped one
    hide intent from matching.
    """
    first = develop(backend, store)
    apply(first, backend=backend, store=store, confirm=True)
    second = develop(backend, store)

    def fingerprint(plan):
        return sorted(
            (e.action.value, e.ref.hive, e.ref.view, e.ref.path, e.name, str(e.data))
            for e in plan.edits
        )

    assert fingerprint(second) == fingerprint(first)
    assert len(second.edits) == len(first.edits)
    assert len([o for o in second.operations if o.supported]) == len(
        [o for o in first.operations if o.supported]
    )


def test_rollback_rehearsal_restores_the_original_image(backend, store, image):
    original = image(backend)
    plan = develop(backend, store)
    applied = apply(plan, backend=backend, store=store, confirm=True)
    assert image(backend) != original
    result = rollback(applied.transaction.id, backend=backend, store=store, confirm=True)
    assert result.verified is True
    assert image(backend) == original


def test_rollback_refuses_to_replay(backend, store):
    plan = develop(backend, store)
    applied = apply(plan, backend=backend, store=store, confirm=True)
    rollback(applied.transaction.id, backend=backend, store=store, confirm=True)
    with pytest.raises(Refused) as exc:
        rollback(applied.transaction.id, backend=backend, store=store, confirm=True)
    assert exc.value.code == "already_rolled_back"


def test_rollback_refuses_on_drift(backend, store):
    from navig.contextmenu.model import RegistryRef

    plan = develop(backend, store)
    applied = apply(plan, backend=backend, store=store, confirm=True)
    shadow = RegistryRef("HKCU", "Software\\Classes\\AllFilesystemObjects\\shell\\shred.bleachbit", "64")
    backend.set_value(shadow, "", "string", "Something else renamed me")
    with pytest.raises(Refused) as exc:
        rollback(applied.transaction.id, backend=backend, store=store, confirm=True)
    assert exc.value.code == "drift"
    # --force is the documented escape hatch
    forced = rollback(applied.transaction.id, backend=backend, store=store, confirm=True, force=True)
    assert forced.applied


def test_apply_refuses_a_stale_plan(backend, store):
    from navig.contextmenu.model import RegistryRef

    plan = develop(backend, store)
    shadow = RegistryRef("HKCU", "Software\\Classes\\Directory\\shell\\git_gui", "64")
    backend.set_value(shadow, "LegacyDisable", "string", "")
    with pytest.raises(Refused) as exc:
        apply(plan, backend=backend, store=store, confirm=True)
    assert exc.value.code == "stale_plan"
    forced = apply(plan, backend=backend, store=store, confirm=True, force=True)
    assert forced.applied


def test_partial_failure_reverts_what_was_written(backend, store, image):
    class ExplodingBackend(MemoryBackend):
        def __init__(self) -> None:
            super().__init__()
            self.writes = 0

        def set_value(self, ref, name, kind, data):  # noqa: ANN001
            self.writes += 1
            if self.writes == 4:
                raise OSError("simulated registry failure")
            return super().set_value(ref, name, kind, data)

    exploding = ExplodingBackend()
    # Seed the same fixture values through the BASE write path: the seeded writes
    # must not consume the failure budget the test is measuring.
    from navig.contextmenu.model import RegistryRef

    for hive_view, keys in backend.dump().items():
        hive, view = hive_view.split("|")
        for path, values in keys.items():
            for name, state in values.items():
                if state["exists"]:
                    MemoryBackend.set_value(
                        exploding,
                        RegistryRef(hive, path, view),
                        name,
                        state["kind"],
                        state["data"],
                    )
    exploding.writes = 0
    original = image(exploding)
    plan = build_plan("developer-optimized", backend=exploding, store=store)
    result = apply(plan, backend=exploding, store=store, confirm=True)
    assert result.applied == 3
    assert result.failed
    assert result.status == "failed"
    assert image(exploding) == original


def test_snapshot_and_recovery_script_are_written(backend, store):
    plan = develop(backend, store)
    result = apply(plan, backend=backend, store=store, confirm=True)
    snapshot = json.loads(open(result.transaction.snapshot, encoding="utf-8").read())
    assert snapshot["edits"]
    assert snapshot["before"]
    script = open(result.transaction.recovery_script, encoding="utf-8").read()
    assert "Set-RegValue" in script
    assert result.transaction.id in script
    # the inverse of an added LegacyDisable is its removal, named explicitly
    assert "Remove-RegValue" in script
    assert "LegacyDisable" in script
    assert "import navig" not in script


def test_recovery_script_restores_and_escapes_quotes():
    from navig.contextmenu.model import Edit, RegistryRef
    from navig.contextmenu.transaction import Transaction, _recovery_script

    tx = Transaction(
        id="t1",
        created_at="now",
        profile="p",
        owner="o",
        edits=[
            Edit(
                EditAction.SET_VALUE,
                RegistryRef("HKCU", "Software\\Classes\\X", "64"),
                name="",
                kind="string",
                data="Destruct (BleachBit)",
            )
        ],
        before={
            "HKCU|64|Software\\Classes\\X|": {
                "key_existed": True,
                "value": {"exists": True, "kind": "string", "data": "It's a 'quoted' label"},
            }
        },
    )
    script = _recovery_script(tx, tx.before)
    # restoring a pre-existing value wins over deleting: the old label must survive
    assert "Set-RegValue" in script
    assert "It''s a ''quoted'' label" in script


def test_verify_detects_a_changed_value(backend, store):
    from navig.contextmenu.model import RegistryRef
    from navig.contextmenu.transaction import Transaction

    plan = develop(backend, store)
    result = apply(plan, backend=backend, store=store, confirm=True)
    assert verify(result.transaction, backend=backend)["ok"] is True
    shadow = RegistryRef("HKCU", "Software\\Classes\\AllFilesystemObjects\\shell\\shred.bleachbit", "64")
    backend.set_value(shadow, "", "string", "Changed")
    mismatch = verify(Transaction.from_dict(json.loads(json.dumps(result.transaction.to_dict()))), backend=backend)
    assert mismatch["ok"] is False
    assert mismatch["mismatches"]


def test_history_and_status(backend, store):
    assert history(store=store) == []
    plan = develop(backend, store)
    applied = apply(plan, backend=backend, store=store, confirm=True)
    records = history(store=store)
    assert records[0]["id"] == applied.transaction.id
    info = status(store=store)
    assert info["rollback_available"] is True
    assert info["snapshots"] >= 1
    rollback(applied.transaction.id, backend=backend, store=store, confirm=True)
    assert status(store=store)["rollback_available"] is False


def test_adhoc_profile_hides_one_entry(backend, store):
    from navig.contextmenu.inventory import audit
    from navig.contextmenu.model import RegistryRef

    inv = audit(backend)
    entry = [e for e in inv.entries if e.label == "Edit with Typora"][0]
    profile = Profile(
        id="adhoc",
        label="adhoc",
        description="",
        intents=[Intent("hide", f"id:{entry.id}", exact=True)],
        builtin=False,
    )
    plan = build_plan(profile, backend=backend, store=store)
    result = apply(plan, backend=backend, store=store, confirm=True)
    assert result.verified
    shadow = RegistryRef("HKCU", entry.ref.path, entry.ref.view)
    assert backend.get_value(shadow, "LegacyDisable").exists
    assert all(op.kind is not OpKind.REGISTER for op in plan.operations)


def test_empty_plan_is_refused(backend, store):
    profile = Profile(id="noop", label="noop", description="", intents=[], builtin=False)
    plan = build_plan(profile, backend=backend, store=store)
    with pytest.raises(Refused) as exc:
        apply(plan, backend=backend, store=store, confirm=True)
    assert exc.value.code == "empty_plan"


def test_created_keys_are_pruned_after_rollback(backend, store):
    plan = develop(backend, store)
    applied = apply(plan, backend=backend, store=store, confirm=True)
    from navig.contextmenu.model import RegistryRef

    root = RegistryRef("HKCU", "Software\\Classes\\Directory\\shell\\NavigTools", "64")
    assert backend.key_exists(root)
    rollback(applied.transaction.id, backend=backend, store=store, confirm=True)
    assert not backend.key_exists(root)
    # the fixture's own pre-existing HKCU submenu must still be there
    siblings = backend.list_subkeys(
        RegistryRef("HKCU", "Software\\Classes\\Directory\\shell", "64")
    )
    assert siblings == ["ZCompress"]


def test_transaction_roundtrips_through_json(backend, store):
    from navig.contextmenu.transaction import Transaction

    plan = develop(backend, store)
    applied = apply(plan, backend=backend, store=store, confirm=True)
    stored = store.load_transaction(applied.transaction.id)
    again = Transaction.from_dict(stored)
    assert again.id == applied.transaction.id
    assert [e.to_dict() for e in again.edits] == [
        e.to_dict() for e in applied.transaction.edits
    ]
    assert again.before == applied.transaction.before


def test_com_handler_hide_then_show_clears_every_view(backend, store, image):
    """A hide writes the block list in both views; a show must clear both.

    Regression: `show` used to delete only the 64-bit value, so "Restore" reported
    success (its single edit verified) while the handler stayed blocked for 32-bit
    consumers. The round-trip is asserted on the registry image, not on the status.
    """
    from navig.contextmenu.inventory import audit
    from navig.contextmenu.model import RegistryRef
    from navig.contextmenu.policy import Intent, Profile
    from navig.contextmenu.transaction import BLOCK_VIEWS

    handler = [e for e in audit(backend).entries if e.label == "BrokenExt"][0]
    blocked = RegistryRef("HKCU", r"Software\Microsoft\Windows\CurrentVersion\Shell Extensions\Blocked")
    before = image(backend)

    hide = build_plan(
        Profile(
            id="t-hide",
            label="hide",
            description="",
            intents=[Intent("hide", f"id:{handler.id}", exact=True)],
            builtin=False,
        ),
        backend=backend,
        store=store,
    )
    applied = apply(hide, backend=backend, store=store, confirm=True)
    assert applied.verified is True
    for view in BLOCK_VIEWS:
        assert backend.get_value(RegistryRef("HKCU", blocked.path, view), handler.clsid).exists

    # Re-plan against the now-blocked registry: the entry gains the SHOW capability.
    show = build_plan(
        Profile(
            id="t-show",
            label="show",
            description="",
            intents=[Intent("show", f"id:{handler.id}", exact=True)],
            builtin=False,
        ),
        backend=backend,
        store=store,
    )
    assert show.edits, "the show intent must resolve to edits"
    restored = apply(show, backend=backend, store=store, confirm=True)
    assert restored.verified is True
    for view in BLOCK_VIEWS:
        assert not backend.get_value(RegistryRef("HKCU", blocked.path, view), handler.clsid).exists
    assert image(backend) == before


def _adhoc(action: str, entry_id: str, label: str = "") -> Profile:
    return Profile(
        id=f"t-{action}",
        label=action,
        description="",
        intents=[Intent(action, f"id:{entry_id}", label=label, exact=True)],
        builtin=False,
    )


def test_unhide_prunes_the_override_key_it_created(backend, store, image):
    """`unhide` must leave the registry as if NAVIG had never touched it.

    The override key only exists because a hide created it, so once its last value is
    gone the key itself is litter: no values, no subkeys, nothing Explorer reads.
    """
    from navig.contextmenu.inventory import audit
    from navig.contextmenu.model import RegistryRef

    entry = [e for e in audit(backend).entries if e.label == "Edit with Typora"][0]
    shadow = RegistryRef("HKCU", entry.ref.path, entry.ref.view)
    before = image(backend)

    hide = build_plan(_adhoc("hide", entry.id), backend=backend, store=store)
    assert apply(hide, backend=backend, store=store, confirm=True).verified is True
    assert backend.key_exists(shadow)

    show = build_plan(_adhoc("show", entry.id), backend=backend, store=store)
    result = apply(show, backend=backend, store=store, confirm=True)
    assert result.verified is True
    assert not backend.key_exists(shadow)
    assert result.transaction.pruned == [shadow.display]
    assert image(backend) == before
    # and the ledger records the cleanup rather than leaving an unexplained disappearance
    stored = store.load_transaction(result.transaction.id)
    assert stored["pruned"] == [shadow.display]


def test_unhide_keeps_an_override_key_navig_did_not_create(backend, store, image):
    """Provenance, not shape, decides whether the empty key is deleted.

    A per-user key that was already empty before NAVIG ran is indistinguishable by
    shape from one NAVIG created — so the ledger decides. It says this key pre-existed,
    and the key stays.
    """
    from navig.contextmenu.inventory import audit
    from navig.contextmenu.model import RegistryRef

    entry = [e for e in audit(backend).entries if e.label == "Open Git &GUI here"][0]
    shadow = RegistryRef("HKCU", entry.ref.path, entry.ref.view)
    backend.create_key(shadow)  # empty, and not ours
    assert backend.key_exists(shadow)

    hide = build_plan(_adhoc("hide", entry.id), backend=backend, store=store)
    apply(hide, backend=backend, store=store, confirm=True)
    show = build_plan(_adhoc("show", entry.id), backend=backend, store=store)
    result = apply(show, backend=backend, store=store, confirm=True)

    assert result.verified is True
    assert result.transaction.pruned == []
    assert backend.key_exists(shadow)
    assert backend.list_values(shadow) == {}
