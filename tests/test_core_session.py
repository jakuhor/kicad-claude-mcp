"""The active project survives a server restart (OP-34)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from kicad_claude import state
from kicad_claude.templates.blank import write_blank_project


@pytest.fixture
def session(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    state.clear_active()
    state.enable_session(tmp_path / "cache" / "session.json")
    yield tmp_path / "cache" / "session.json"
    state._session_file = None
    state.clear_active()


def test_restart_restores_project_and_board(session, tmp_path):
    write_blank_project(tmp_path / "p", "p")
    (tmp_path / "p" / "alt.kicad_pcb").write_text((tmp_path / "p" / "p.kicad_pcb").read_text())
    state.set_active(tmp_path / "p", "p")
    state.set_active_board("alt.kicad_pcb")
    state.remember()
    state.clear_active()                       # the restart
    proj = state.restore()
    assert proj is not None and proj.name == "p"
    assert state.get_active_board_filename() == "alt.kicad_pcb"


def test_no_restore_when_the_project_is_gone_or_another_dir(session, tmp_path, monkeypatch):
    write_blank_project(tmp_path / "p", "p")
    state.set_active(tmp_path / "p", "p")
    state.remember()
    state.clear_active()
    other = tmp_path / "elsewhere"
    other.mkdir()
    monkeypatch.chdir(other)
    assert state.restore() is None             # keyed by working directory
    monkeypatch.chdir(tmp_path)
    (tmp_path / "p" / "p.kicad_sch").unlink()
    assert state.restore() is None             # files gone
    assert len(json.loads(session.read_text())) == 1


def test_nothing_written_without_enable(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert state._session_file is None
    state.remember()                           # tests and library use: no file
    assert not any(tmp_path.iterdir())


def test_a_restored_project_is_read_only_until_set_project(session, tmp_path):
    """OP-62: a script that forgot set_project edited the live files."""
    from kicad_claude.adapters import safe_write, sch_io

    write_blank_project(tmp_path / "p", "p")
    state.set_active(tmp_path / "p", "p")
    state.remember()
    state.clear_active()                       # the restart
    sch = state.restore().sch_path
    before = sch.read_bytes()
    tree = sch_io.parse_file(sch)              # reading works
    with pytest.raises(state.ProjectNotConfirmedError, match="p.kicad_pro.*set_project"):
        safe_write.save_tree(sch, tree)
    assert sch.read_bytes() == before and not (tmp_path / "p" / ".backups").exists()
    state.set_active(tmp_path / "p", "p")
    assert safe_write.save_tree(sch, tree) is not None


def _start_server(cwd, code, **env):
    root = Path(__file__).parent.parent
    base = {k: v for k, v in os.environ.items() if k not in ("SSLKEYLOGFILE", "KICAD_MCP_PROJECT")}
    r = subprocess.run([sys.executable, "-c", "import os, server\nfrom kicad_claude import state\n" + code],
                       cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60,
                       env={**base, "PYTHONPATH": str(root), "XDG_CACHE_HOME": str(cwd / "cache"), **env})
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


def test_server_start_drops_the_tls_keylog(tmp_path):
    """OP-61: Avast's SSLKEYLOGFILE made OpenSSL abort the server."""
    code = "from kicad_claude.utils.tls import ssl_context\nssl_context()\nprint(os.environ.get('SSLKEYLOGFILE'))"
    assert _start_server(tmp_path, code, SSLKEYLOGFILE="\\\\.\\aswMonFltProxy\\1") == "None"
    assert _start_server(tmp_path, code, SSLKEYLOGFILE=str(tmp_path / "keys.log")) == "None"


def test_server_start_opens_the_project_from_the_environment(tmp_path):
    write_blank_project(tmp_path / "p", "p")
    code = "state.check_confirmed()\nprint(state.get_active_or_none() and state.get_active().name)"
    assert _start_server(tmp_path, code, KICAD_MCP_PROJECT=str(tmp_path / "p")) == "p"
    assert _start_server(tmp_path, code, KICAD_MCP_PROJECT=str(tmp_path / "gone")) == "None"
