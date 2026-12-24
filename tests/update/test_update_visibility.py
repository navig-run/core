"""Update visibility: plugin rows, host package/container parsing, and the daily monitor."""

from __future__ import annotations

import asyncio
import json

from navig.monitoring.checks import Sample, image_is_pinned, parse_containers, parse_packages
from navig.notify.monitors import release_updates as ru
from navig.update.models import VersionInfo
from navig.update.plugins import outdated
from navig.update.system import HostUpdates, summarize

APT = """===PM===
apt
===APT===
openssl/noble-security 3.0.13-0ubuntu3.5 amd64 [upgradable from: 3.0.13-0ubuntu3.4]
curl/noble-updates 8.5.0-2ubuntu10.7 amd64 [upgradable from: 8.5.0-2ubuntu10.6]
libssl3t64/noble-security,noble-updates 3.0.13-0ubuntu3.5 amd64 [upgradable from: 3.0.13-0ubuntu3.4]
===DNF===
===REBOOT===
1796800000
===NOW===
1797707200
"""


class TestPackages:
    def test_apt_counts_security_and_reboot_age(self):
        d = parse_packages(APT)
        assert d["manager"] == "apt"
        assert d["upgradable"] == 3
        assert d["security"] == 2
        assert d["reboot_required"] is True
        assert d["reboot_age_days"] == 10.5

    def test_no_reboot(self):
        d = parse_packages(APT.replace("1796800000", "none"))
        assert d["reboot_required"] is False and d["reboot_age_days"] is None


class TestContainers:
    def test_pinning_rules(self):
        assert image_is_pinned("nginx:1.27.3")
        assert image_is_pinned("ghcr.io/x/y@sha256:" + "a" * 64)
        assert image_is_pinned("1345a79179cc")
        assert image_is_pinned("localhost:5000/app:2.1")
        assert not image_is_pinned("docker.gitea.com/gitea-mcp-server:latest")
        assert not image_is_pinned("redis")
        assert not image_is_pinned("localhost:5000/app")

    def test_parse(self):
        out = "web\tnginx:1.27\ncache\tredis\nmcp\tgitea-mcp-server:latest\n"
        d = parse_containers(out)
        assert d["running"] == 3
        assert [c["name"] for c in d["unpinned"]] == ["cache", "mcp"]
        assert parse_containers("NODOCKER") is None


class TestSummary:
    def test_attention_and_fingerprint(self):
        samples = [
            Sample("outpost", "packages.manager", "apt", "name", 0, "ssh"),
            Sample("outpost", "packages.upgradable", 106, "count", 0, "ssh"),
            Sample("outpost", "packages.security", 23, "count", 0, "ssh"),
            Sample("outpost", "packages.reboot_required", 1, "bool", 0, "ssh"),
            Sample("outpost", "packages.reboot_age_days", 10.5, "days", 0, "ssh"),
            Sample("outpost", "containers.running", 28, "count", 0, "ssh"),
            Sample("outpost", "container.dozzle.unpinned_image", "amir20/dozzle:latest", "image", 0, "ssh"),
        ]
        h = summarize("outpost", samples, [])
        assert h.attention == ["23 security updates", "reboot pending 10.5 days", "1 container image unpinned"]
        assert h.fingerprint() != HostUpdates("outpost").fingerprint()
        assert json.loads(json.dumps(h.to_dict()))["security"] == 23

    def test_fresh_reboot_is_not_nagged(self):
        h = HostUpdates("x", reboot_required=True, reboot_age_days=1.0)
        assert h.attention == []


class TestPluginRows:
    DISTS = [
        {"name": "navig-telegram", "version": "0.1.6", "direct_url": None},
        {"name": "navig-email", "version": "0.4.7", "direct_url": None},
        {"name": "navig-outpost", "version": "0.1.0", "direct_url": {"url": "file:///x", "dir_info": {"editable": True}}},
        {"name": "navig-private", "version": "0.1.0", "direct_url": None},
    ]

    def _fetch(self, name):
        return {
            "navig-telegram": ("0.1.7", None),
            "navig-email": ("0.4.7", None),
            "navig-private": (None, "not on PyPI"),
        }[name]

    def test_statuses(self):
        rows = {r.name: r for r in outdated("stable", None, dists=self.DISTS, fetch=self._fetch)}
        assert rows["navig-telegram"].status == "outdated" and rows["navig-telegram"].latest == "0.1.7"
        assert rows["navig-email"].status == "current"
        assert rows["navig-outpost"].status == "local"
        assert rows["navig-private"].status == "unpublished"

    def test_network_error_is_an_error_not_current(self):
        rows = outdated("stable", None, dists=self.DISTS[:1], fetch=lambda n: (None, "PyPI: timed out"))
        assert rows[0].status == "error"


class TestReleaseMonitor:
    def _vi(self, latest="3.35.0", error=None, current="3.34.0"):
        return VersionInfo("local", current=current, latest=latest, source_name="PyPI", error=error)

    def _run(self, monkeypatch, tmp_path, vi, sent):
        monkeypatch.setattr(ru, "plan_local", lambda: vi)
        monkeypatch.setattr(ru, "watch_hosts", lambda: [])

        async def fake_dispatch(kind, title, body, **kw):
            sent.append((kind, title, body))
            return {}

        import navig.notify as notify_pkg

        monkeypatch.setattr(notify_pkg, "dispatch", fake_dispatch)
        return asyncio.run(ru.check_once(state_file=tmp_path / "s.json"))

    def test_notifies_once_per_target(self, monkeypatch, tmp_path):
        sent: list = []
        self._run(monkeypatch, tmp_path, self._vi(), sent)
        self._run(monkeypatch, tmp_path, self._vi(), sent)
        assert len(sent) == 1 and sent[0][0] == "update_available"
        assert "navig update run" in sent[0][2]
        self._run(monkeypatch, tmp_path, self._vi("3.36.0"), sent)
        assert len(sent) == 2

    def test_source_error_is_logged_not_pushed(self, monkeypatch, tmp_path):
        sent: list = []
        state = self._run(monkeypatch, tmp_path, self._vi(latest=None, error="source error: down"), sent)
        assert sent == [] and state["error"].startswith("source error")

    def test_up_to_date_is_silent(self, monkeypatch, tmp_path):
        sent: list = []
        self._run(monkeypatch, tmp_path, self._vi(latest="3.34.0"), sent)
        assert sent == []

    def test_pacing(self):
        import datetime as dt

        now = dt.datetime(2026, 12, 19, 12, tzinfo=dt.timezone.utc)
        assert ru.seconds_until_due(None) == 0
        assert ru.seconds_until_due((now - dt.timedelta(hours=23)).isoformat(), now=now) == 3600
        assert ru.seconds_until_due("garbage") == 0

    def test_host_attention_notifies_on_change_only(self, monkeypatch, tmp_path):
        sent: list = []

        async def fake_dispatch(kind, title, body, **kw):
            sent.append(body)
            return {}

        import navig.notify as notify_pkg
        import navig.update.system as system

        monkeypatch.setattr(notify_pkg, "dispatch", fake_dispatch)
        rows = {"h": HostUpdates("h", upgradable=5, security=2, containers=0)}

        async def fake_collect(host, config=None):
            return rows["h"]

        monkeypatch.setattr(system, "collect_host_updates", fake_collect)
        state: dict = {}
        asyncio.run(ru._check_hosts(state, ["h"]))
        asyncio.run(ru._check_hosts(state, ["h"]))
        assert len(sent) == 1 and "2 security updates" in sent[0]
        rows["h"] = HostUpdates("h", upgradable=5, security=3, containers=0)
        asyncio.run(ru._check_hosts(state, ["h"]))
        assert len(sent) == 2
