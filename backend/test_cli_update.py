from __future__ import annotations

import sys
import types
from pathlib import Path
from unittest.mock import Mock

import pytest

import cli_update
from cli_update import (
    is_cli_too_old_error,
    parse_required_cli_version,
    parse_version_tuple,
    plugin_package_version,
    schedule_cli_update_on_plugin_load,
    update_claude_cli,
    version_less,
)

def test_installer_finds_powershell_without_path(tmp_path, monkeypatch):
    """'[WinError 2] The system cannot find the file specified' on PCs whose PATH lacks
    PowerShell: the installer now starts it by its full Windows path."""
    exe = tmp_path / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"MZ")
    monkeypatch.setenv("SystemRoot", str(tmp_path))
    monkeypatch.setenv("PATH", "")
    assert cli_update.powershell_exe() == str(exe)
    ran = []
    monkeypatch.setattr(cli_update, "_run", lambda argv, **kw: ran.append(argv) or types.SimpleNamespace(returncode=0, stdout="", stderr=""))
    monkeypatch.setattr(cli_update.os, "name", "nt")
    assert cli_update._install_cli() == {"ok": True}
    assert ran[0][0] == str(exe)
    exe.unlink()  # no Windows PowerShell at all: the bare name, as before
    assert cli_update.powershell_exe() == "powershell"


def test_darwin_installs_with_install_sh_and_finds_local_bin(tmp_path, monkeypatch):
    """macOS: Claude's install.sh, then ~/.local/bin/claude (no .exe)."""
    ran = []
    monkeypatch.setattr(cli_update, "_run", lambda argv, **kw: ran.append(argv) or types.SimpleNamespace(returncode=0, stdout="", stderr=""))
    with monkeypatch.context() as m:  # os.name only while no Path is made (pathlib reads it)
        m.setattr(cli_update.os, "name", "posix")
        m.setattr(sys, "platform", "darwin")
        assert cli_update._install_cli() == {"ok": True}
    assert ran == [["bash", "-lc", "curl -fsSL https://claude.ai/install.sh | bash"]]

    try:
        import claude_auth
    except ModuleNotFoundError:  # run without the app on the path: stand in for its which_cli
        monkeypatch.setitem(sys.modules, "backend.agent.coding_agents.base", types.SimpleNamespace(which_cli=lambda *a: ""))
        monkeypatch.delitem(sys.modules, "claude_auth", raising=False)
        import claude_auth

    exe = tmp_path / ".local" / "bin" / "claude"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"\xcf\xfa\xed\xfe")  # Mach-O
    monkeypatch.setattr(claude_auth.Path, "home", classmethod(lambda cls: tmp_path))
    assert claude_auth._default_claude_bin() == str(exe.resolve())


_ERR = (
    "API Error: 400 Claude Code 2.1.206 does not support this model; "
    "version 2.1.251 or newer is required. Run 'claude update', or update "
    "the Claude desktop app, then try again."
)


def test_parse_cli_version():
    assert parse_version_tuple("2.1.206 (Claude Code)") == (2, 1, 206)
    assert parse_version_tuple("not a version") is None


def test_parse_required_from_fable_error():
    assert parse_required_cli_version(_ERR) == (2, 1, 251)
    assert is_cli_too_old_error(_ERR)
    assert not is_cli_too_old_error("rate limit exceeded")
    assert version_less((2, 1, 206), (2, 1, 251))
    assert not version_less((2, 1, 251), (2, 1, 251))


def test_plugin_register_schedules_update():
    init = Path(__file__).with_name("__init__.py").read_text(encoding="utf-8")
    adapter = Path(__file__).with_name("claude_code_adapter.py").read_text(encoding="utf-8")
    assert "schedule_cli_update_on_plugin_load" in init
    assert "update_claude_cli" in adapter
    assert "is_cli_too_old_error" in adapter
    assert parse_version_tuple(plugin_package_version()), "plugin.json version unreadable"


def _core_reason(monkeypatch, reason):
    core = types.ModuleType("frontend.ide_apply")
    core.auto_apply_skip_reason = lambda: reason
    monkeypatch.setitem(sys.modules, "frontend.ide_apply", core)


@pytest.mark.parametrize("older_core", [False, True])
def test_sandboxed_ducky_never_runs_claude(monkeypatch, older_core):
    """A sandboxed test build (panel port 4300) ran `claude update` against the
    person's real ~/.local/bin/claude.exe; neither plugin load nor the heal may."""
    run = Mock(side_effect=AssertionError("claude CLI spawned"))
    started = []
    monkeypatch.setattr(cli_update, "_run", run)
    monkeypatch.setattr(cli_update, "needs_plugin_load_update", Mock(return_value=True))
    monkeypatch.setattr(cli_update, "threading", types.SimpleNamespace(
        Thread=lambda **kw: types.SimpleNamespace(start=lambda: started.append(kw["name"])),
    ))
    monkeypatch.delenv("DUCKY_SKIP_CLI_UPDATE", raising=False)
    monkeypatch.setenv("UEFN_DUCKY_PANEL_PORT", "4300")
    reason = "panel port 4300 is not the default 4200"
    if older_core:
        monkeypatch.setitem(sys.modules, "frontend.ide_apply", None)  # core without the check
    else:
        _core_reason(monkeypatch, reason)
    schedule_cli_update_on_plugin_load()
    assert started == []
    result = update_claude_cli("claude.exe")
    assert result["ok"] is False and reason in result["error"]
    run.assert_not_called()

    _core_reason(monkeypatch, "")  # the person's own Ducky still updates
    schedule_cli_update_on_plugin_load()
    assert started == ["claude-cli-update"]


if __name__ == "__main__":
    test_parse_cli_version()
    test_parse_required_from_fable_error()
    test_plugin_register_schedules_update()
    print("ok")
