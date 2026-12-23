"""A save after a FAILED load must not overwrite the populated file on disk.

Review F0160: the wipe guard only refused an exactly-empty dict. After a failed
load the snapshot is ``{}`` (or a last-known-good cache), and ``set_global`` adds
one key before saving — a non-empty dict that used to replace the whole
unreadable-but-populated ``config.yaml`` with a single setting.
"""

from __future__ import annotations

import yaml

from navig.core import incidents

CORRUPT = "deck:\n  api_key: KEEP\nother: [unterminated\n"


def _cfg_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("NAVIG_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("NAVIG_DATA_DIR", str(tmp_path / "data"))
    return tmp_path


def test_set_global_over_a_corrupt_populated_file_leaves_disk_untouched(monkeypatch, tmp_path):
    d = _cfg_dir(monkeypatch, tmp_path)
    cfg = d / "config.yaml"
    cfg.write_text(CORRUPT, encoding="utf-8")
    before = cfg.read_bytes()

    from navig.config import ConfigManager

    ConfigManager(config_dir=d).set_global("x.y", 1)

    assert cfg.read_bytes() == before
    events = [e["event"] for e in incidents.recent(limit=10)]
    assert incidents.WIPE_REFUSED in events


def test_save_resumes_onto_the_file_once_it_parses_again(monkeypatch, tmp_path):
    d = _cfg_dir(monkeypatch, tmp_path)
    cfg = d / "config.yaml"
    cfg.write_text(CORRUPT, encoding="utf-8")

    from navig.config import ConfigManager

    cm = ConfigManager(config_dir=d)
    snapshot = cm.global_config  # the failed load: {} with no cache
    assert snapshot == {}
    cfg.write_text(yaml.safe_dump({"deck": {"api_key": "KEEP"}}), encoding="utf-8")

    snapshot["x"] = {"y": 1}
    cm._save_global_config(snapshot)

    on_disk = yaml.safe_load(cfg.read_text(encoding="utf-8"))
    assert on_disk["deck"]["api_key"] == "KEEP"  # the file's content survived
    assert on_disk["x"] == {"y": 1}  # and our key was written onto it
