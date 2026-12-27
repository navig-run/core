"""A client's SSH tunnel to its Brain is not a second NAVIG authority.

Measured 2026-12-25 on a client workstation: ``ssh -N -L 8789:127.0.0.1:8789 <brain>`` held
the gateway port, and doctor reported "a second NAVIG authority is running (stop it…)" plus
"two authorities; stop the local one". Following that advice cuts the client off its Brain.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest

from navig.commands import doctor as doc

pytestmark = pytest.mark.unit

TUNNEL = ["ssh", "-N", "-o", "ServerAliveInterval=30", "-L", "8789:127.0.0.1:8789", "brainhost"]
GATEWAY = ["python", "-m", "navig", "gateway", "start"]


@pytest.mark.parametrize(
    "argv",
    [
        TUNNEL,
        ["C:\\Windows\\System32\\OpenSSH\\ssh.exe", *TUNNEL[1:]],
        ["/usr/bin/ssh", "-NL", "127.0.0.1:8789:127.0.0.1:8789", "brainhost"],
        ["ssh", "-L8789:localhost:8789", "brainhost"],
        ["ssh", "-L", "[::1]:8789:[::1]:8789", "brainhost"],
        ["ssh", "-L", "1:h:1", "-L", "8789:127.0.0.1:8789", "brainhost", "sleep", "9"],
    ],
)
def test_a_forward_of_the_port_names_its_host(argv):
    assert doc._ssh_tunnel_host(argv, 8789) == "brainhost"


@pytest.mark.parametrize(
    "argv",
    [
        [],
        GATEWAY,
        ["ssh", "brainhost"],
        ["ssh", "-L", "9000:127.0.0.1:8789", "brainhost"],  # another local port
        ["ssh", "-R", "8789:127.0.0.1:8789", "brainhost"],  # remote forward
        ["ssh", "brainhost", "-L", "8789:127.0.0.1:8789"],  # part of the remote command
        ["python", "ssh", "-L", "8789:127.0.0.1:8789", "brainhost"],
        ["sshd", "-L", "8789:127.0.0.1:8789", "brainhost"],
    ],
)
def test_anything_else_is_not_a_tunnel(argv):
    assert doc._ssh_tunnel_host(argv, 8789) is None


@pytest.fixture
def machine(monkeypatch, tmp_path):
    """Listeners on 8789 by command line, with or without a brain link."""
    import psutil

    def setup(*cmdlines, linked=True):
        procs = {100 + i: c for i, c in enumerate(cmdlines)}
        link = tmp_path / "brain-link.json"
        if linked:
            link.write_text(
                json.dumps({"brainName": "the-brain", "url": "https://x.test/a", "token": "t"}),
                encoding="utf-8",
            )
        monkeypatch.setattr(doc, "_brain_link_path", lambda: link)
        monkeypatch.setattr(doc, "_port_owner_pids", lambda _p: set(procs))
        monkeypatch.setattr(doc, "_managed_daemon_pids", set)
        monkeypatch.setattr(psutil, "Process", lambda pid: MagicMock(cmdline=lambda: procs[pid]))
        sock = MagicMock()
        sock.__enter__.return_value = sock
        sock.connect_ex.return_value = 0
        monkeypatch.setattr(doc.socket, "socket", lambda *_a, **_k: sock)
        monkeypatch.setattr(doc, "_gateway_reachable", lambda *_a: True)
        monkeypatch.setattr(doc, "_gateway_owner", lambda _p: " ".join(cmdlines[0]))

    return setup


def test_a_linked_client_with_its_tunnel_is_healthy(machine, monkeypatch):
    machine(TUNNEL)
    monkeypatch.setattr(doc, "_health_answers", lambda _p: True)
    port, role = doc._gateway_owner_row(8789), doc._brain_role_row()
    assert port[1] is True and "brainhost" in port.detail, port.detail
    assert role[1] is True and "the-brain" in role.detail, role.detail
    gateway = doc.check_gateway(8789)[0]
    assert gateway[1] is True and "tunnel" in gateway.detail, gateway.detail


def test_an_open_tunnel_to_a_dead_brain_is_not_green(machine, monkeypatch):
    machine(TUNNEL)
    monkeypatch.setattr(doc, "_health_answers", lambda _p: False)
    row = doc.check_gateway(8789)[0]
    assert row[1] is False and "does not answer" in row.detail, row.detail


def test_health_needs_a_navig_answer_not_just_an_open_port():
    """The shape of a tunnel whose far end is down: accepts, then closes with no reply."""
    import socket
    import threading

    with socket.create_server(("127.0.0.1", 0)) as srv:
        t = threading.Thread(target=lambda: srv.accept()[0].close(), daemon=True)
        t.start()
        assert doc._health_answers(srv.getsockname()[1], timeout=2) is False
        t.join(5)


def test_a_real_local_gateway_on_a_client_is_still_red(machine):
    machine(GATEWAY)
    assert doc._gateway_owner_row(8789)[0] == doc._ERR
    assert doc._brain_role_row()[0] == doc._ERR


def test_a_gateway_beside_the_tunnel_is_still_red(machine):
    """IPv4 and IPv6 loopback can have different owners: one tunnel must not hide the other."""
    machine(TUNNEL, GATEWAY)
    assert doc._gateway_owner_row(8789)[0] == doc._ERR
    assert doc._brain_role_row()[0] == doc._ERR


def test_a_tunnel_without_a_link_warns(machine):
    machine(TUNNEL, linked=False)
    row = doc._gateway_owner_row(8789)
    assert row[1] is False and row[0] == doc._WARN
    assert doc.check_gateway(8789)[0][1] is False


@pytest.mark.parametrize(("linked", "healthy"), [(True, True), (False, False)])
def test_no_auto_start_is_right_only_for_a_client(machine, monkeypatch, tmp_path, linked, healthy):
    machine(TUNNEL, linked=linked)
    runtime = tmp_path / "runtime"
    python = doc.capabilities.python_in_venv(runtime / "venv")
    python.parent.mkdir(parents=True)
    python.touch()
    monkeypatch.setattr("navig.platform.navig_cli.venv_imports_navig", lambda _p: (True, ""))
    monkeypatch.setattr(doc, "_runtime_dir", lambda: runtime)
    monkeypatch.setattr(doc, "_daemon_autostart", lambda: (False, "systemd"))
    rows = [r for r in doc.check_runtime() if r.label == "daemon auto-start"]
    assert [r[1] for r in rows] == [healthy], rows
