"""Anthropic gateway — LLM provider + Claude Code via host registries."""

from __future__ import annotations

from pathlib import Path
from typing import Any

_INSTALL_HELP = (
    "Ducky installs and updates the Claude Code CLI for you when this plugin "
    "is installed or updated — you should not run `claude update` yourself. "
    "If it is still missing, Ducky will retry on the next chat. Needs the "
    "`claude` CLI (not the Claude Desktop chat app)."
)


def _fetch_models(api_key: str, **_kw: Any) -> Any:
    from .model_fetch import fetch_models

    return fetch_models(api_key)


def _fetch_usage(api_key: str, **kw: Any) -> Any:
    from .usage import fetch_usage

    return fetch_usage(api_key, model=str(kw.get("model") or ""))


def _anthropic_id_for_family(family: str) -> str:
    fam = (family or "").strip().lower()
    try:
        from .claude_code_adapter import claude_code_specific_rows

        rows = claude_code_specific_rows()
        if fam:
            hits = [r["id"] for r in rows if fam in r["id"].lower()]
            if hits:
                hits.sort(reverse=True)
                return hits[0]
        if rows:
            return str(rows[0]["id"])
    except Exception:
        pass
    return fam


def _resolve_api_fallback(model_id: str) -> tuple[str, str] | None:
    try:
        from backend.plugin_api import has_key
    except ImportError:  # app older than backend.plugin_api
        from backend.agent.secrets import has_key

    if not has_key("anthropic"):
        return None
    mid = (model_id or "").strip()
    if mid.lower().startswith("claude"):
        return "anthropic", mid
    resolved = _anthropic_id_for_family(mid)
    if not resolved:
        return None
    return "anthropic", resolved


def _complete_one_shot(*, model: str, system: str, user: str) -> str:
    import os
    import subprocess

    from .claude_auth import resolve_claude_bin

    binary = resolve_claude_bin("")
    if not binary:
        raise ValueError(
            "Claude Code CLI not found. Install `claude` or add an Anthropic API key."
        )
    try:
        from backend.plugin_api import write_prompt_file
    except ImportError:  # app older than backend.plugin_api
        from backend.agent.coding_agents.mcp_inject import write_prompt_file

    sys_path = write_prompt_file(system, conv_id="oneshot-sys") if system.strip() else None
    argv = [
        binary,
        "-p",
        "--output-format",
        "text",
        "--model",
        model or _anthropic_id_for_family(""),
    ]
    if sys_path is not None:
        argv.extend(["--append-system-prompt-file", str(sys_path)])
    run_kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "timeout": 180,
        "encoding": "utf-8",
        "errors": "replace",
        "input": user,
    }
    if os.name == "nt":
        run_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(argv, **run_kwargs)
    finally:
        if sys_path is not None:
            try:
                sys_path.unlink(missing_ok=True)
            except OSError:
                pass
    out = (proc.stdout or "").strip()
    err = (proc.stderr or "").strip()
    if proc.returncode != 0:
        raise ValueError(err or out or "Claude Code completion failed")
    if not out:
        raise ValueError("Claude Code returned empty response")
    return out


def _thinking_env(thinking_effort: str) -> dict[str, str]:
    try:
        from backend.plugin_api import normalize_thinking_effort
    except ImportError:  # app older than backend.plugin_api
        from backend.agent.thinking_effort import normalize_thinking_effort
    from .anthropic_provider import BUDGET

    effort = normalize_thinking_effort(thinking_effort)
    env: dict[str, str] = {}
    budget = BUDGET.get(effort, 0)
    if budget > 0:
        env["MAX_THINKING_TOKENS"] = str(budget)
    # Adaptive-thinking models (Opus 4.6+) ignore MAX_THINKING_TOKENS; the CLI's effort env sets them.
    if effort in ("low", "medium", "high", "xhigh", "max"):
        env["CLAUDE_CODE_EFFORT_LEVEL"] = effort
    return env


def _skills_dir() -> str:
    return str(Path.home() / ".claude" / "skills")


def _before_launch(
    *,
    conv: Any,
    user_text: str,
    cli_path: str,
    cwd: str,
    push: Any,
    run_id: str,
    agent_id: str,
    emit_assistant: Any,
    **_kw: Any,
) -> dict[str, Any] | None:
    from .claude_auth import (
        claude_definitely_logged_out,
        clear_pending_auth,
        continue_claude_login,
        get_pending_auth,
        prompt_claude_login_in_settings,
    )

    pending = get_pending_auth(conv.id)
    if pending:
        outcome = continue_claude_login(
            conv_id=conv.id, user_text=user_text, cli_path=cli_path, push=push
        )
        if outcome.get("logged_in") and outcome.get("deferred_prompt") is not None:
            return {"__run_prompt__": str(outcome.get("deferred_prompt") or "")}
        if outcome.get("restart"):
            clear_pending_auth(conv.id)
            started = prompt_claude_login_in_settings(
                conv_id=conv.id,
                deferred_prompt=str(outcome.get("deferred_prompt") or user_text),
                push=push,
            )
            return emit_assistant(
                conv,
                agent_id=agent_id,
                reply=str(started.get("message") or ""),
                push=push,
                run_id=run_id,
                ok=True,
                status="needs_login",
            )
        return emit_assistant(
            conv,
            agent_id=agent_id,
            reply=str(outcome.get("message") or outcome.get("error") or "Login still pending."),
            push=push,
            run_id=run_id,
            ok=bool(outcome.get("ok") or outcome.get("needs_login")),
            error=str(outcome.get("error") or ""),
            status="needs_login"
            if outcome.get("needs_login")
            else ("done" if outcome.get("ok") else "error"),
        )

    if not claude_definitely_logged_out(cli_path):
        return None

    started = prompt_claude_login_in_settings(
        conv_id=conv.id,
        deferred_prompt=user_text,
        push=push,
    )
    return emit_assistant(
        conv,
        agent_id=agent_id,
        reply=str(started.get("message") or "Claude login required."),
        push=push,
        run_id=run_id,
        ok=True,
        status="needs_login",
    )


def _on_needs_login(
    *,
    conv: Any,
    user_text: str,
    cli_path: str,
    cwd: str,
    push: Any,
    run_id: str,
    agent_id: str,
    reply: str,
    result: Any,
    emit_assistant: Any,
    **_kw: Any,
) -> dict[str, Any]:
    from .claude_auth import prompt_claude_login_in_settings

    started = prompt_claude_login_in_settings(
        conv_id=conv.id,
        deferred_prompt=user_text,
        push=push,
    )
    return emit_assistant(
        conv,
        agent_id=agent_id,
        reply=str(started.get("message") or reply),
        push=push,
        run_id=run_id,
        ok=True,
        status="needs_login",
        blocks=getattr(result, "blocks", None),
    )


def _login(*, cwd: str = "", cli_path: str = "", push: Any = None, **_kw: Any) -> dict[str, Any]:
    """Settings → Log in: listed terminal tab + modal (clickable URL + code)."""
    from .claude_auth import SETTINGS_CONV, start_claude_login

    return start_claude_login(
        conv_id=SETTINGS_CONV,
        cwd=cwd,
        cli_path=cli_path,
        deferred_prompt="",
        push=push,
    )


def _login_submit(*, code: str = "", cli_path: str = "", cwd: str = "", **_kw: Any) -> dict[str, Any]:
    from .claude_auth import SETTINGS_CONV, submit_claude_login_code

    return submit_claude_login_code(code=code, cli_path=cli_path, cwd=cwd, conv_id=SETTINGS_CONV)


def _login_status(*, cli_path: str = "", **_kw: Any) -> dict[str, Any]:
    from .claude_auth import SETTINGS_CONV, claude_login_status

    return claude_login_status(cli_path=cli_path, conv_id=SETTINGS_CONV)


def _login_cancel(**_kw: Any) -> dict[str, Any]:
    from .claude_auth import SETTINGS_CONV, cancel_claude_login

    return cancel_claude_login(conv_id=SETTINGS_CONV)


def _logout(*, cli_path: str = "", **_kw: Any) -> dict[str, Any]:
    from .claude_auth import claude_logout

    return claude_logout(cli_path)


# Core's account registry runs Claude Code as any login: each account is a
# CLAUDE_CONFIG_DIR (None = the CLI's own folder, the "default" account).


def _account_cli() -> str:
    """The Claude Code CLI path set in Settings, or '' for the default lookup."""
    try:
        try:
            from backend.plugin_api import coding_agent_cfg
        except ImportError:  # app older than backend.plugin_api
            from backend.agent.coding_agents.settings_helpers import coding_agent_cfg
        try:
            from backend.plugin_api import PanelSettings
        except ImportError:  # app older than backend.plugin_api
            from frontend.settings import PanelSettings

        return str(coding_agent_cfg(PanelSettings.load(), "claude_code").get("cli_path") or "")
    except Exception:
        return ""


def _account_env(config_dir: Any) -> dict[str, str]:
    return {"CLAUDE_CONFIG_DIR": str(config_dir)} if config_dir else {}


def _account_login(config_dir: Any) -> dict[str, Any]:
    from .claude_auth import resolve_claude_bin

    binary = resolve_claude_bin(_account_cli())
    if not binary:
        # Log in with no CLI installs it; the row reads Installing… then Logged out.
        from .cli_update import INSTALLING, install_in_background

        install_in_background()
        raise ValueError(INSTALLING)
    return {"argv": [binary, "auth", "login"], "env": _account_env(config_dir)}


def _account_status(config_dir: Any) -> dict[str, Any]:
    from .claude_auth import claude_auth_status, resolve_claude_bin

    if not resolve_claude_bin(_account_cli()):
        from .cli_update import install_state

        return {"loggedIn": False, **install_state()}
    s = claude_auth_status(_account_cli(), config_dir=config_dir)
    out: dict[str, Any] = {"loggedIn": bool(s.get("loggedIn"))}
    if s.get("email"):
        out["email"] = s["email"]
    plan = s.get("subscriptionType") or s.get("plan")
    if plan:
        out["plan"] = plan
    return out


def _account_logout(config_dir: Any) -> dict[str, Any]:
    from .claude_auth import claude_logout

    return claude_logout(_account_cli(), config_dir=config_dir)


def _account_usage(config_dir: Any) -> Any:
    from .accounts import PRIMARY
    from .usage import account_windows

    return account_windows(str(config_dir) if config_dir else PRIMARY) or []


def _account_primary() -> str:
    from .accounts import PRIMARY, account_config_dir

    folder = account_config_dir(PRIMARY)
    try:
        (folder / "projects").mkdir(parents=True, exist_ok=True)  # So every account links one sessions folder.
    except OSError:
        pass
    return str(folder)


def account_hooks() -> dict[str, Any]:
    """The ``register_coding_agent`` extras core's account registry calls."""
    from .accounts import SHARED_DIRS, SHARED_FILES
    from .failover import is_usage_limit_error

    return {
        "account_env": _account_env,
        "account_login": _account_login,
        "account_status": _account_status,
        "account_logout": _account_logout,
        "account_usage": _account_usage,
        "account_shared": {"dirs": list(SHARED_DIRS), "files": list(SHARED_FILES), "primary": _account_primary},
        "is_limit_error": is_usage_limit_error,
    }


def _cache_ttl_s() -> int:
    """Prefix-cache TTL: 1h when Settings → extendedCacheTtl is on (plugin default)."""
    try:
        try:
            from backend.plugin_api import prefs_plugin_get
        except ImportError:  # app older than backend.plugin_api
            from frontend.ui_web.plugin_host_api import prefs_plugin_get

        if prefs_plugin_get("anthropic").get("extendedCacheTtl") is False:
            return 300
    except Exception:
        pass
    return 3600


def register(api) -> None:
    from .anthropic_provider import AnthropicProvider, is_quota_error
    from .claude_code_adapter import ClaudeCodeAdapter

    from .model_fetch import clear_model_cache

    api.register_llm_provider(
        "anthropic",
        factory=lambda api_key, model, **kw: AnthropicProvider(api_key, model, **kw),
        fetch_models=_fetch_models,
        fetch_usage=_fetch_usage,
        test_key_model="claude-haiku-4-5-20251001",
        tool_schema="anthropic",
        clear_model_cache=clear_model_cache,
        cache_mode="cached",
        cache_ttl_s=_cache_ttl_s,
        cost_mode="inclusive_input",
        shows_thinking_effort=True,
        is_quota_error=is_quota_error,
    )
    api.register_coding_agent(
        "claude_code",
        factory=lambda: ClaudeCodeAdapter(),
        complete_one_shot=_complete_one_shot,
        resolve_api_fallback=_resolve_api_fallback,
        aliases=["claude", "claudecode", "claude_code_cli"],
        skills_dir=_skills_dir,
        # Claude Code's Skill tool is off with the rest of its own tools: Ducky's
        # skill packs load through `skill_read_subskill`.
        native_skills=False,
        thinking_env=_thinking_env,
        before_launch=_before_launch,
        on_needs_login=_on_needs_login,
        login=_login,
        login_submit=_login_submit,
        login_status=_login_status,
        login_cancel=_login_cancel,
        logout=_logout,
        settings_defaults={
            "enabled": True,
            "cli_path": "",
            "default_args": "",
            "permission_mode": "acceptEdits",
        },
        install_help=_INSTALL_HELP,
        token_provider="anthropic",
        login_status_ok="logged in",
        shows_thinking_effort=True,
        # Every approval mode of a chat's permissions button works here: Ask before
        # changes, Accept edits and Allow everything.
        chat_permission_modes=("ask", "edits", "all"),
        **account_hooks(),
    )
    try:
        from .accounts import migrate_account2

        if migrate_account2():
            api.log("Moved Claude account 2 into Settings accounts as \"Account 2\"")
    except Exception:
        pass
    api.register_ide_hookup("claude", label="Claude")
    try:
        from .cli_update import schedule_cli_update_on_plugin_load

        schedule_cli_update_on_plugin_load()
    except Exception:
        pass
    from . import graph_nodes

    graph_nodes.register_nodes(api)
    api.log("Anthropic gateway contribution active (Providers + Claude Code + IDE)")
