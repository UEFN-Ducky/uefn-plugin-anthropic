"""Claude Code CLI adapter — subprocess + stream-json + session resume.

Every turn runs ``claude -p --output-format stream-json``. This plugin owns
``--resume``: it captures ``session_id`` from init/result events and passes
it back on later turns. Core only stores the id.
"""

from __future__ import annotations

import inspect
import json
import math
import os
import re
import shlex
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

try:
    from backend.plugin_api import base as _coding_base
except ImportError:  # app older than backend.plugin_api
    from backend.agent.coding_agents import base as _coding_base
try:
    from backend.plugin_api import CodingAgentCapabilities, CodingAgentInfo, CodingAgentLaunchResult
except ImportError:  # app older than backend.plugin_api
    from backend.agent.coding_agents.base import (
        CodingAgentCapabilities,
        CodingAgentInfo,
        CodingAgentLaunchResult,
    )
from .claude_auth import is_claude_logged_in, resolve_claude_bin
from . import failover, quick_helper
try:
    from backend.plugin_api import finalize_cli_turn, truncate_tool_result
except ImportError:  # app older than backend.plugin_api
    from backend.agent.coding_agents.cli_shared import finalize_cli_turn, truncate_tool_result
try:
    try:
        from backend.plugin_api import exit_detail
    except ImportError:  # app older than backend.plugin_api
        from backend.agent.coding_agents.cli_shared import exit_detail
except ImportError:  # core before exit details (Nov 10 2026)
    exit_detail = None
try:
    from backend.plugin_api import proc_exec as _proc_exec
except ImportError:  # app older than backend.plugin_api
    from backend.agent.coding_agents import proc_exec as _proc_exec
try:
    from backend.plugin_api import run_streaming_process
except ImportError:  # app older than backend.plugin_api
    from backend.agent.coding_agents.proc_exec import run_streaming_process
try:
    from backend.plugin_api import coding_agent_cfg
except ImportError:  # app older than backend.plugin_api
    from backend.agent.coding_agents.settings_helpers import coding_agent_cfg


def _legacy_normalize_mode(mode: str | None = "agent") -> str:
    if mode is None or mode == "":
        return "agent"
    if isinstance(mode, str) and mode.strip().lower() in ("agent", "ask", "plan"):
        return mode.strip().lower()
    raise ValueError("Invalid coding-agent mode")


# Published hosts may lack the mode helper and optional constructor fields.
# Inspect named parameters rather than catching unrelated constructor failures.
normalize_coding_mode = getattr(_coding_base, "normalize_coding_mode", _legacy_normalize_mode)
_CAPABILITY_PARAMETERS = inspect.signature(CodingAgentCapabilities).parameters
_RESULT_PARAMETERS = inspect.signature(CodingAgentLaunchResult).parameters


def _launch_result(**kwargs: Any) -> CodingAgentLaunchResult:
    for name in ("requested_mode", "effective_mode"):
        if name not in _RESULT_PARAMETERS:
            kwargs.pop(name, None)
    return CodingAgentLaunchResult(**kwargs)


_CLAUDE_CODE_INSTALL_PS = "irm https://claude.ai/install.ps1 | iex"
_CLAUDE_CODE_PATH_HINT = r"%USERPROFILE%\.local\bin"

_PERMISSION_MODES = ("acceptEdits", "bypassPermissions", "default", "plan")

# Headless Claude Code denies every call its permission mode doesn't already allow (a
# shell command, a write outside the project). Ducky core's hook turns each one into an
# Allow/Deny card in the chat instead.
_PERMISSION_PROMPT_TOOL = "mcp__uefn__ducky_permission_prompt"


def _valid_ducky_mcp_config(config_path: str) -> bool:
    """Validate the required server before any CLI setup; this is not a live probe.

    --strict-mcp-config only selects config sources. The text-stdin transport
    sends the prompt before init callbacks, so it cannot gate task execution on
    that later connection/catalog report.
    """
    if not config_path or not config_path.strip():
        return False
    config = json.loads(Path(config_path).read_text(encoding="utf-8"))
    if not isinstance(config, dict):
        return False
    servers = config.get("mcpServers")
    if not isinstance(servers, dict):
        return False
    server = servers.get("uefn")
    if not isinstance(server, dict):
        return False
    transport = server.get("type", "stdio")
    if transport == "stdio":
        command = server.get("command")
        args = server.get("args", [])
        if not isinstance(command, str) or not command.strip():
            return False
        if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
            return False
        mapping = server.get("env", {})
    elif transport in ("http", "streamable-http", "sse", "ws"):
        url = server.get("url")
        if not isinstance(url, str) or not url.strip():
            return False
        # Claude owns ${VAR}/${VAR:-default} expansion, including unset-variable
        # warnings and credential filtering. Do not read secrets or validate an
        # unresolved template as a literal URL. The original file goes to the
        # CLI unchanged; expansion and the resulting endpoint are runtime checks.
        # https://code.claude.com/docs/en/mcp#environment-variable-expansion-in-mcpjson
        if not re.search(r"\$\{[A-Za-z_][A-Za-z0-9_]*(?::-[^}]*)?\}", url):
            parsed = urlsplit(url)
            schemes = ("ws", "wss") if transport == "ws" else ("http", "https")
            if parsed.scheme not in schemes or not parsed.hostname:
                return False
        mapping = server.get("headers", {})
    else:
        return False
    return isinstance(mapping, dict) and all(
        isinstance(key, str) and isinstance(value, str) for key, value in mapping.items()
    )


def _core_has_permission_prompt() -> bool:
    """Older Ducky builds lack the hook; passing it anyway would fail every turn."""
    try:
        import importlib.util

        return importlib.util.find_spec("backend.tools.panel.permission_prompt") is not None
    except Exception:
        return False


def _chat_permission_mode(conv_id: str, configured: str) -> str:
    """``--permission-mode`` from the chat's own approval mode (Ducky's permissions button):
    "Ask before changes" sends file edits to the approval card too. A Ducky build without
    per-chat modes keeps the mode from Settings."""
    try:
        try:
            from backend.plugin_api import claude_permission_mode
        except ImportError:  # app older than backend.plugin_api
            from backend.tools.panel.permission_prompt import claude_permission_mode
    except ImportError:
        return configured
    try:
        return str(claude_permission_mode(conv_id, configured) or configured)
    except Exception:
        return configured


# ── Model menu ───────────────────────────────────────────────────────────────
# `claude --model` accepts family aliases (opus/sonnet/…) *or* concrete ids.
# Live list: /v1/models when an API key is set, else Anthropic's public
# deprecations table (no key). No hardcoded version pins.
_MODELS_TTL_S = 3600.0
_CACHE_SOURCE = "live"

_MODELS_RETRY_S = 60.0

_models_lock = threading.Lock()
_models_cache: list[dict[str, Any]] | None = None
_models_cache_at = 0.0
_models_refreshing = False
_models_attempt_at = 0.0


def _family_of(model_id: str) -> str:
    """First alphabetic name token of a Claude model id — its CLI alias.

    ``claude-opus-4-8`` → ``opus``; ``claude-3-5-sonnet-20241022`` → ``sonnet``;
    ``claude-fable-5`` → ``fable``. Returns "" for ids with no family word
    (e.g. ``claude-2-1``), which the caller drops.
    """
    for tok in (model_id or "").lower().split("-"):
        if tok.isalpha() and tok not in ("claude", "latest"):
            return tok
    return ""


def _display_name_for(model_id: str, display_name: str = "") -> str:
    name = (display_name or "").strip()
    if name:
        return name
    mid = (model_id or "").strip()
    # claude-opus-4-8 → Claude Opus 4.8
    parts = mid.split("-")
    if len(parts) >= 3 and parts[0] == "claude":
        fam = parts[1].title()
        ver = parts[2:]
        if len(ver) >= 2 and ver[0].isdigit() and ver[1].isdigit() and len(ver[1]) <= 2:
            return f"Claude {fam} {ver[0]}.{ver[1]}"
        if ver and ver[0].isdigit():
            return f"Claude {fam} {ver[0]}"
        return f"Claude {fam}"
    return mid


def _is_chat_model_id(model_id: str) -> bool:
    """Drop non-chat Anthropic catalog rows (embeddings, etc.)."""
    mid = (model_id or "").lower()
    if not mid.startswith("claude"):
        return False
    if any(x in mid for x in ("embed", "moderat", "rerank", "tts", "whisper")):
        return False
    return bool(_family_of(mid))


def _row(model_id: str, display_name: str = "") -> dict[str, Any]:
    mid = (model_id or "").strip()
    row: dict[str, Any] = {
        "id": mid,
        "name": _display_name_for(mid, display_name),
        "provider": "Claude Code",
    }
    try:
        from .model_fetch import anthropic_thinking_menu
    except ImportError:
        from model_fetch import anthropic_thinking_menu

    menu = anthropic_thinking_menu(mid, cli=True)
    if menu:
        row["thinking_menu"] = menu
        row["supports_thinking_effort"] = True
    return row


def _fetch_api_model_rows() -> list[dict[str, Any]]:
    """Concrete rows from /v1/models when an Anthropic API key is set."""
    try:
        try:
            from backend.plugin_api import get_key, has_key
        except ImportError:  # app older than backend.plugin_api
            from backend.agent.secrets import get_key, has_key

        if not has_key("anthropic"):
            return []
        try:
            from backend.plugin_api import fetch_models
        except ImportError:  # app older than backend.plugin_api
            from backend.agent.model_fetch import fetch_models
        from .model_fetch import canonical_model_id

        rows: list[dict[str, Any]] = []
        seen: set[str] = set()
        for m in fetch_models("anthropic", get_key("anthropic") or ""):
            mid = canonical_model_id(str(getattr(m, "id", "") or ""))
            if not mid or mid in seen or not _is_chat_model_id(mid):
                continue
            seen.add(mid)
            dn = str(getattr(m, "display_name", "") or getattr(m, "name", "") or "")
            rows.append(_row(mid, dn))
        rows.sort(key=lambda r: r["id"], reverse=True)
        return rows
    except Exception:
        return []


def _fetch_docs_model_rows() -> list[dict[str, Any]]:
    """OAuth / no-key path — scrape Anthropic's public active-model table."""
    try:
        from .model_fetch import fetch_public_active_model_ids

        # Keep the docs order: Anthropic lists newest first within each family.
        return [_row(mid) for mid in fetch_public_active_model_ids() if _is_chat_model_id(mid)]
    except Exception:
        return []


def _fetch_catalog_model_rows() -> list[dict[str, Any]]:
    return _fetch_api_model_rows() or _fetch_docs_model_rows()


def _models_cache_path() -> Path | None:
    try:
        try:
            from backend.plugin_api import default_app_data_dir
        except ImportError:  # app older than backend.plugin_api
            from frontend.settings import default_app_data_dir

        return default_app_data_dir() / "coding_agents" / "claude_code_models.json"
    except Exception:
        return None


def _read_models_disk_cache(*, allow_stale: bool = False) -> list[dict[str, Any]] | None:
    path = _models_cache_path()
    if path is None:
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    # Ignore pre-live caches that still unioned a hardcoded fallback list.
    if str(data.get("source") or "") != _CACHE_SOURCE:
        return None
    if not allow_stale and time.time() - float(data.get("fetched_at") or 0) > _MODELS_TTL_S:
        return None
    models = data.get("models")
    if not isinstance(models, list):
        return None
    rows = [
        _row(str(m.get("id") or "").strip(), str(m.get("name") or m.get("id") or "").strip())
        for m in models
        if isinstance(m, dict) and str(m.get("id") or "").strip()
    ]
    return rows or None


def _write_models_disk_cache(models: list[dict[str, Any]]) -> None:
    path = _models_cache_path()
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {"fetched_at": time.time(), "source": _CACHE_SOURCE, "models": models},
                indent=2,
            ),
            encoding="utf-8",
        )
    except OSError:
        pass


def _announce_new_models() -> None:
    """Open pickers re-read the list now, not when the app's 10-minute detect cache expires."""
    try:
        try:
            from backend.plugin_api import invalidate_detect_cache, kick_detect_refresh
        except ImportError:  # app older than backend.plugin_api
            from backend.agent.coding_agents.base import invalidate_detect_cache, kick_detect_refresh

        invalidate_detect_cache()
        kick_detect_refresh()
    except Exception:
        pass


def _refresh_models_async() -> None:
    """Refresh concrete model list off the hot detect() path (single flight).

    A refresh only marks the cache fresh when it actually returns rows, so while
    the catalog fetch is failing the cache stays stale and every caller asks for
    another one. Single-flight stops those overlapping but not repeating, so a
    failing fetch would run back-to-back for as long as the app was open. Record
    the attempt as well as the success and wait _MODELS_RETRY_S between tries.
    """
    global _models_refreshing, _models_attempt_at
    now = time.time()
    with _models_lock:
        if _models_refreshing or (now - _models_attempt_at) < _MODELS_RETRY_S:
            return
        _models_refreshing = True
        _models_attempt_at = now

    def _worker() -> None:
        global _models_cache, _models_cache_at, _models_refreshing
        rows = _fetch_catalog_model_rows()
        with _models_lock:
            before = {r["id"] for r in _models_cache or []}
            if rows:
                _models_cache = rows
                _models_cache_at = time.time()
                _write_models_disk_cache(rows)
            _models_refreshing = False
        # detect() already answered with the old list; only a real change is news.
        if rows and {r["id"] for r in rows} != before:
            _announce_new_models()

    threading.Thread(target=_worker, name="claude-code-models", daemon=True).start()


def claude_code_specific_rows() -> list[dict[str, Any]]:
    """Concrete model ids for the picker (cached; never blocks detect())."""
    global _models_cache, _models_cache_at
    now = time.time()
    with _models_lock:
        cache = _models_cache
        fresh = cache is not None and (now - _models_cache_at) < _MODELS_TTL_S
    if not fresh:
        disk = _read_models_disk_cache(allow_stale=False)
        if disk:
            with _models_lock:
                _models_cache = disk
                _models_cache_at = now
            cache = disk
        else:
            stale = _read_models_disk_cache(allow_stale=True)
            if stale and cache is None:
                with _models_lock:
                    _models_cache = stale
                cache = stale
        if cache is None:
            # Cold start (fresh install, no cache yet): fetch inline so the first
            # picker open already shows real ids instead of bare family aliases.
            rows = _fetch_catalog_model_rows()
            if rows:
                with _models_lock:
                    _models_cache = rows
                    _models_cache_at = now
                _write_models_disk_cache(rows)
                cache = rows
        else:
            _refresh_models_async()
    return list(cache) if cache else []


def claude_code_model_rows() -> list[dict[str, Any]]:
    """Picker rows: concrete model ids only (no family '(latest)' shortcuts)."""
    return claude_code_specific_rows()


def _claude_desktop_installed() -> bool:
    """True when the Claude Desktop chat app is present (not the same as Claude Code CLI)."""
    appdata = os.environ.get("APPDATA", "").strip()
    if not appdata:
        return False
    return (Path(appdata) / "Claude" / "claude_desktop_config.json").is_file()


def _claude_code_missing_status() -> str:
    if _claude_desktop_installed():
        return (
            "Claude Desktop is installed, but Ducky needs the separate Claude Code CLI "
            f"(`claude` in PowerShell). Install: {_CLAUDE_CODE_INSTALL_PS} — add "
            f"{_CLAUDE_CODE_PATH_HINT} to your user PATH, restart terminals and Ducky."
        )
    return (
        "Claude Code CLI not found — Ducky will install it automatically "
        "(not Claude Desktop). If this stays, send another message or "
        f"Settings → Store → Update Anthropic. Manual fallback: {_CLAUDE_CODE_INSTALL_PS}"
    )


# With Ducky's tools attached, Claude Code's own are off: every command, edit, search,
# web call and picture goes through Ducky (a terminal tab the person can watch and stop,
# the change journal). ToolSearch stays: it loads Ducky's deferred tools. The one other is
# Agent, for the quick helpers the app shows (quick_helper.py).
DUCKY_ONLY_TOOLS = "ToolSearch"
# The same built-ins by name, for a Claude Code too old for --tools.
NATIVE_TOOLS_DENY = (
    "Bash,BashOutput,KillShell,KillBash,PowerShell,Monitor,Read,Write,Edit,MultiEdit,"
    "NotebookEdit,NotebookRead,Glob,Grep,LS,WebFetch,WebSearch,Task,Agent,TaskCreate,TaskGet,"
    "TaskList,TaskStop,TaskUpdate,TodoWrite,Skill,SlashCommand,AskUserQuestion,EnterWorktree,"
    "ExitWorktree,Workflow,Artifact,ArtifactComments,ArtifactData,CronCreate,CronDelete,CronList,"
    "ScheduleWakeup,RemoteTrigger,PushNotification,SendMessage,ListAgents,DesignSync,ReportFindings"
)


def _without_tools_flag(parts: list[str]) -> list[str]:
    """Saved extra args never bring Claude Code's own tools back."""
    out: list[str] = []
    skip = False
    for part in parts:
        if skip:
            skip = False
            continue
        if part == "--tools":
            skip = True
            continue
        if part.startswith("--tools="):
            continue
        out.append(part)
    return out


def build_claude_argv(
    *,
    binary: str,
    prompt: str,
    system_prompt: str,
    model: str,
    mcp_config_path: str,
    extra_args: str,
    session_id: str,
    permission_mode: str,
    image_dirs: list[str] | None = None,
    system_prompt_file: str = "",
    prompt_via_stdin: bool = False,
    read_only: bool = False,
    auto_compact_window: int = 0,
    helper_file: str = "",
) -> list[str]:
    """Argv for one streaming turn (unit-testable, no side effects).

    Prefer ``system_prompt_file`` + ``prompt_via_stdin=True`` so long pastes never
    hit Windows CreateProcess WinError 206 (command line / env too long).
    """
    argv = [binary, "-p"]
    if prompt_via_stdin:
        # One stream-json user line on stdin, which stays open for the turn so Stop
        # can send an interrupt; the adapter closes it after the result event.
        argv.extend(["--input-format", "stream-json"])
    argv.extend(["--output-format", "stream-json", "--verbose", "--include-partial-messages"])
    if mcp_config_path:
        argv.extend(["--mcp-config", mcp_config_path, "--strict-mcp-config"])
        # The injected `uefn` bridge is pre-approved: the user picked this agent.
        argv.extend(["--allowedTools", "mcp__uefn" + (f",mcp__{quick_helper.SERVER}" if helper_file else "")])
        argv.extend(["--tools", DUCKY_ONLY_TOOLS + (",Agent" if helper_file else "")])
        if _core_has_permission_prompt():
            argv.extend(["--permission-prompt-tool", _PERMISSION_PROMPT_TOOL])
    mode = "plan" if read_only else (permission_mode if permission_mode in _PERMISSION_MODES else "acceptEdits")
    argv.extend(["--permission-mode", mode])
    denied = [*(["Edit,Write,NotebookEdit,Bash,ExitPlanMode"] if read_only else []), *([quick_helper.DENY] if helper_file else [])]
    if denied:
        argv.extend(["--disallowedTools", ",".join(denied)])
    # Attachment folders and every added project except cwd. Claude Code has no
    # --image flag; --add-dir is how its Read tool opens those paths.
    for directory in image_dirs or []:
        argv.extend(["--add-dir", directory])
    if session_id:
        argv.extend(["--resume", session_id])
    # The CLI rebuilds its system prompt per run — --resume restores only the
    # message history. Append on EVERY turn, or the persona/skills/no-batching
    # rules silently vanish from turn 2 onward.
    sys_file = (system_prompt_file or "").strip()
    if sys_file:
        argv.extend(["--append-system-prompt-file", sys_file])
    elif system_prompt.strip():
        argv.extend(["--append-system-prompt", system_prompt])
    if model and model not in ("", "default"):
        argv.extend(["--model", model])
    else:
        raise ValueError("Claude Code requires a model alias or id")
    # Before the user's extra args, so their own --settings still wins. Claude Code 2.x
    # leaves thinking summaries out of stream-json unless showThinkingSummaries is on.
    settings: dict[str, Any] = {"showThinkingSummaries": True}
    if auto_compact_window > 0:
        settings["autoCompactWindow"] = int(auto_compact_window)
    if helper_file:
        # Claude asks before each start, in every permission mode: the app answers how many may work at once.
        settings["permissions"] = {"ask": ["Agent"]}
        argv.extend(["--agents", helper_file])
    argv.extend(["--settings", json.dumps(settings)])
    extra = (extra_args or "").strip()
    if "--thinking-display" not in extra:
        # In -p mode the CLI ignores showThinkingSummaries: only this (hidden) flag gets summary
        # text into thinking blocks (CLI 2.1.337); without it they arrive empty.
        argv.extend(["--thinking-display", "summarized"])
    if extra and not read_only:
        parts = shlex.split(extra, posix=False)
        argv.extend(_without_tools_flag(parts) if mcp_config_path else parts)
    # Long user prompts must ride stdin (prompt_via_stdin), not argv.
    if not prompt_via_stdin:
        argv.append(prompt)
    return argv


def prompt_cache_ttl_s(cache_creation: Any) -> int:
    """Seconds the prompt cache a step wrote lives: 3600 (1 h tier), 300 (5 min) or 0 (none)."""
    if not isinstance(cache_creation, dict):
        return 0
    if int(cache_creation.get("ephemeral_1h_input_tokens") or 0) > 0:
        return 3600
    if int(cache_creation.get("ephemeral_5m_input_tokens") or 0) > 0:
        return 300
    return 0


# Nov 17 2026 token audit: with no cap, Claude chats ran to 950K+ before compacting and 56% of
# the spend was turns re-reading over 400K. Ducky's context checkpoints (30%, 50%, 70% of the
# window) now make the agent compact or start fresh early; this is only the forced backstop.
DEFAULT_AUTO_COMPACT_WINDOW = 950_000
# The forced compact never sits past this share of the model's window.
WINDOW_SHARE = 0.95
# Model id -> the context window its last result reported (contextWindow).
_MODEL_WINDOWS: dict[str, int] = {}


def capped_compact_window(choice: int, model_window: int) -> int:
    """``choice`` at most 95% of a known window; 0 (Claude Code's default) stays 0."""
    if choice <= 0 or model_window <= 0:
        return choice
    return min(choice, int(model_window * WINDOW_SHARE))


def auto_compact_window() -> int:
    """The Settings → LLMs "auto-compact after" choice in tokens; 0 = Claude Code's default.

    ``autoCompactAfter`` ("0" = Claude Code's default) replaced ``autoCompactWindow``, whose ""
    meant both "never chosen" and "Claude Code default": an old 150K/300K/500K choice is kept,
    an old "" gets the new default. Prefs never carry manifest defaults, so the default lives here."""
    try:
        try:
            from backend.plugin_api import prefs_plugin_get
        except ImportError:  # app older than backend.plugin_api
            from frontend.ui_web.plugin_host_api import prefs_plugin_get

        prefs = prefs_plugin_get("anthropic")
    except Exception:
        return DEFAULT_AUTO_COMPACT_WINDOW
    raw = str(prefs.get("autoCompactAfter") or "").strip()
    if raw.isdigit():
        return int(raw)
    old = str(prefs.get("autoCompactWindow") or "").strip()
    return int(old) if old.isdigit() and int(old) > 0 else DEFAULT_AUTO_COMPACT_WINDOW


def claude_env(env: dict[str, str], *, helpers: bool = False) -> dict[str, str]:
    """Process env for one Claude Code turn. A value the user set in their own env wins."""
    out = {**env, "MCP_TIMEOUT": "60000", **(quick_helper.ENV if helpers else {})}
    # Auto tool search inlines every MCP schema while they fit a share of the window:
    # all of Ducky's tools, every turn, on 1M-context models. Always defer them.
    if "ENABLE_TOOL_SEARCH" not in os.environ:
        out.setdefault("ENABLE_TOOL_SEARCH", "true")
    return out


# An app that shows a chat's helpers can also stop one.
_APP_SHOWS_HELPERS = hasattr(_proc_exec, "stop_helper")
# Claude Code's path -> its version, as detect() last read it (before every turn).
_VERSIONS: dict[str, str] = {}


def _helper_file(binary: str, mcp_config_path: str) -> str:
    """The quick helper this turn's agent may send, for ``--agents``. "" = none: switched off, or an
    app or a Claude Code that can't show one, ask about it and stop it."""
    if not _APP_SHOWS_HELPERS or not _core_has_permission_prompt():
        return ""
    on, model = quick_helper.chosen()
    if not on:
        return ""
    from .cli_update import read_cli_version

    if not quick_helper.new_enough(_VERSIONS.get(binary) or read_cli_version(binary)):
        return ""
    try:
        return quick_helper.write_definition(mcp_config_path, model)
    except Exception:
        return ""  # an agent without helpers beats no agent


def _switch_text(from_account: str, to_account: str) -> str:
    return f"{failover.label(from_account)} is at its limit — continuing on {failover.label(to_account)}…"


def _quiet_attempt(state: "_StreamState", blocks: list[dict[str, Any]], streamed: str) -> bool:
    """Nothing reached the model or a tool: only Claude's own limit message came back."""
    used = any(state.usage.get(k) for k in (
        "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "cost_usd",
    ))
    return not (state.saw_model_work or blocks or streamed or used)


_COMPACT_TIMEOUT_S = 300.0
_QUICK_RETRY_S = 60.0
_TOO_LONG = re.compile(r"prompt is too long|context.?(window|length)|too many tokens|maximum context")
# ponytail: a pointer to the chat, not a summary; the agent re-reads what it needs.
_FRESH_AFTER_TOO_LONG = (
    "<ducky-note>Your previous Claude Code session for this chat got too long for the model, so this "
    "turn starts a fresh one. Every message is still in the chat: re-read only what you need "
    "(ducky_read_chat, ducky_get_plan, project_memory_list) and carry on.</ducky-note>\n\n"
)
_TOOLS_RETRY_WAIT_S = 10.0


def _wait_for_ducky_tools(cancel: threading.Event | None) -> None:
    """Up to 10 s for Ducky's shared tool server to answer again (it restarts, or a burst of
    chats starts at once); a short pause when there is no shared server to ask."""
    deadline = time.monotonic() + _TOOLS_RETRY_WAIT_S
    try:
        try:
            from backend.plugin_api import shared_mcp
        except ImportError:  # app older than backend.plugin_api
            from backend.bridge import shared_mcp

        shared = shared_mcp.enabled()
    except Exception:  # noqa: BLE001 - older core: just pause
        shared_mcp, shared = None, False
    while time.monotonic() < deadline and not (cancel is not None and cancel.is_set()):
        try:
            if shared and shared_mcp._daemon_answers(timeout_s=min(3.0, deadline - time.monotonic())):
                return
        except Exception:  # noqa: BLE001
            shared = False
        if not shared:
            (cancel or threading.Event()).wait(2.0)
            return
        (cancel or threading.Event()).wait(0.25)


# Shown with its running time after it: "... (about a minute) · 40s".
COMPACTING = "Compacting the conversation to free up room (about a minute)"


def _tokens(n: int) -> str:
    """951_234 -> '951K', 1_250_000 -> '1.3M'."""
    return f"{n / 1_000_000:.1f}M" if n >= 1_000_000 else f"{round(n / 1000)}K"


def compaction_note(meta: Any, *, before_turn: bool = False) -> tuple[str, str]:
    """What the chat says about one compaction (``compact_boundary``'s ``compact_metadata``:
    ``trigger`` auto | manual, ``pre_tokens``): the status line, and a note left in the reply
    where it happened, so the chat keeps why. No note when the reason is not known."""
    meta = meta if isinstance(meta, dict) else {}
    try:
        size = int(meta.get("pre_tokens") or 0)
    except (TypeError, ValueError):
        size = 0
    at = f" at {_tokens(size)} tokens" if size > 0 else ""
    trigger = str(meta.get("trigger") or "")
    if before_turn:
        status = f"Conversation compacted before this turn{at}, at the agent's context checkpoint"
        why = f"Before this turn{at}, at the agent's context checkpoint: Claude Code summarized the older part."
    elif trigger == "auto":
        status = f"Conversation compacted{at}: it reached the auto-compact limit. Continuing"
        why = (f"It reached Claude Code's auto-compact limit{at} (the setting \"Claude Code: auto-compact "
               "after\"), so Claude Code summarized the older part to keep going.")
    elif trigger == "manual":
        status = f"Conversation compacted{at}, as asked (/compact). Continuing"
        why = f"Asked for with /compact{at}: Claude Code summarized the older part."
    else:
        return "Conversation compacted. Continuing", ""
    return status, f"\n\n> [!NOTE] Conversation compacted\n> {why} Earlier messages stay in this chat.\n\n"


def _compact_cold_session(argv: list[str], *, cwd: str, env: dict[str, str], conv_id: str, run_id: str,
                          push: Any, cancel: threading.Event | None) -> str:
    """Summarize the resumed session before this turn: the agent chose it at a context
    checkpoint (or left the last one unanswered). Returns the session to resume next; ''
    leaves the turn unchanged."""
    push({"type": "status", "conv_id": conv_id, "run_id": run_id, "waiting": "compacting_idle",
          "text": "Compacting this chat first, as the agent chose at its context checkpoint (about a minute)"})
    state = _StreamState(conv_id, run_id, lambda _event: None)
    proc = run_streaming_process(
        argv=argv, cwd=cwd, env_extra=claude_env(env, helpers="--agents" in argv), conv_id=conv_id, on_line=state.on_line,
        timeout_s=_COMPACT_TIMEOUT_S, cancel=cancel, stdin_data=_stream_json_user_line("/compact"),
    )
    if proc.returncode != 0 or proc.cancelled or proc.timed_out or state.is_error:
        return ""
    if state.session_id:
        status, note = compaction_note(state.compacted, before_turn=True)
        push({"type": "status", "conv_id": conv_id, "run_id": run_id, "text": status})
        push({"type": "text_delta", "conv_id": conv_id, "run_id": run_id, "text": note.lstrip()})
    return state.session_id or ""


def _with_chat_captures(image_dirs: list[str], conv_id: str) -> list[str]:
    """Let Read open screenshots saved in this chat's attachments folder."""
    try:
        try:
            from backend.plugin_api import chat_attachments_dir
        except ImportError:  # app older than backend.plugin_api
            from frontend.ui_web.conversation_attachments import chat_attachments_dir

        extra = chat_attachments_dir(conv_id, create=True)
    except Exception:
        extra = None
    if extra is None:
        return image_dirs
    path = str(extra)
    if path in image_dirs:
        return image_dirs
    return [*image_dirs, path]


def claude_extra_dirs(cwd: str, image_paths: list[str] | None = None) -> list[str]:
    """Dirs beyond cwd that this turn may read: image folders and added projects."""
    dirs = sorted({str(Path(p).resolve().parent) for p in (image_paths or [])})
    try:
        try:
            from backend.plugin_api import load_recent_projects
        except ImportError:  # app older than backend.plugin_api
            from frontend.ui_web.recent_projects import load_recent_projects

        cwd_key = os.path.normcase(str(Path(cwd).resolve()))
        dirs += [
            p
            for p in load_recent_projects()
            if os.path.normcase(str(Path(p).resolve())) != cwd_key and Path(p).is_dir()
        ]
    except Exception:
        pass
    return dirs


def _image_prompt_suffix(image_paths: list[str]) -> str:
    if not image_paths:
        return ""
    listed = "\n".join(f"- {p}" for p in image_paths)
    return (
        "\n\nThe user attached image file(s) with this message. Look at each with Ducky's "
        f"`view_image` tool (pass the absolute path):\n{listed}"
    )


def _stream_json_user_line(text: str, message_id: str = "") -> str:
    """One ``--input-format stream-json`` user message line: the prompt, or (with an id the CLI
    repeats once Claude reads it) a message the person sent mid-turn."""
    message = {"role": "user", "content": [{"type": "text", "text": text}]}
    return json.dumps({"type": "user", "message": message, **({"uuid": message_id} if message_id else {})}) + "\n"


def _control_line(request: dict[str, Any]) -> str:
    return json.dumps({"type": "control_request", "request_id": uuid.uuid4().hex, "request": request})


# The CLI repeats each user message on stdout when Claude reads it (stream-json input only).
_REPLAY_FLAG = "--replay-user-messages"
# conv id -> the running attempt's state, for send_user_message and request_stop (core builds
# an adapter per call).
_LIVE: dict[str, "_StreamState"] = {}


# Older cores close stdin after the write; stream-json input still works then.
_KEEP_STDIN_OPEN = "keep_stdin_open" in inspect.signature(run_streaming_process).parameters
# Cores up to 1.2.431 write stdin_data before they read the CLI's output: an old chat's prompt,
# bigger than the pipe buffer, deadlocked there and the chat sat on Thinking (Oct 25 2026). On
# those the prompt goes through the stdin writer on its own thread (_StreamState.attach_stdin).
_CORE_FEEDS_STDIN_LATE = hasattr(_proc_exec, "StdinWriter") and hasattr(_proc_exec.StdinWriter, "write_soon")


def _tool_result_to_text(content: Any) -> str:
    """Flatten a tool_result content payload (string or text blocks) for the UI."""
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text") or ""))
        text = "\n".join(parts)
    else:
        text = ""
    return truncate_tool_result(text)


class _StreamState:
    """Accumulates one stream-json turn: deltas, tools, session id, result.

    Tool events follow the panel's pairing contract: a ``tool`` event opens a
    running chip and the VERY NEXT ``tool_done`` event closes it (the UI pairs
    them positionally). Claude can batch several tool_use blocks in one turn,
    so only one chip is shown at a time; the rest queue until theirs resolves.
    """

    def __init__(self, conv_id: str, run_id: str, push: Callable[[dict[str, Any]], None], *, require_ducky: bool = False) -> None:
        self.require_ducky = require_ducky
        self.ducky_connected = False
        self.ducky_connection_failed = False
        self.conv_id = conv_id
        self.run_id = run_id
        self.push = push
        self.session_id = ""
        # The last compact_boundary's compact_metadata ({trigger, pre_tokens}).
        self.compacted: dict[str, Any] = {}
        self.streamed_text: list[str] = []
        self.final_text = ""
        self.is_error = False
        self.error_text = ""
        self.saw_json = False
        self.saw_work = False
        # Model output or tool traffic; not Claude's own "<synthetic>" error message.
        self.saw_model_work = False
        self.model = ""
        self.usage: dict[str, Any] = {}
        # Last assistant-step context window (input+cache). result.usage is
        # cumulative across num_turns — do not use that sum as "current context".
        self._last_step_context_tokens = 0
        self._seen_usage_ids: set[str] = set()
        # Prompt cache: the tier the session last wrote (seconds) and when a step last used it.
        self._cache_ttl_s = 0
        self._cache_used_at = 0.0
        # Ordered thinking/text/tool_call blocks in the embedded agent's persisted
        # format, so the turn's steps survive a panel reload (not just the reply).
        self.blocks: list[dict[str, Any]] = []
        self._seg_text: list[str] = []
        self._seg_thinking: list[str] = []
        # Per API message (reset on message_start): did deltas already carry this kind?
        self._saw_text_delta = False
        self._saw_thinking_delta = False
        self._thinking_started = 0.0
        # Pending tool bookkeeping for the pairing contract.
        self._tools: dict[str, dict[str, Any]] = {}
        self._shown_tool: str | None = None
        self._tool_queue: list[str] = []
        # Delta coalescing: every push becomes a GUI-thread evaluate_js call, and
        # --include-partial-messages emits deltas every few tokens — pushing each
        # one saturates the panel's message pump and freezes clicks. Buffer and
        # flush in chunks instead.
        self._delta_buf: list[str] = []
        self._delta_kind: str = "text_delta"
        self._delta_last_flush = 0.0
        # Tool input streaming progress (input_json_delta).
        self._input_tool = "tool"
        self._input_chars = 0
        self._input_last_emit = 0.0
        self.stdin_writer: Any = None
        self.pending_stdin = ""
        # The person's messages on Claude's stdin that it has not read yet: message id -> (steer id, text).
        self.takes_messages = False
        self._unread: dict[str, tuple[str, str]] = {}
        self._stopping = False
        # Guards the three above against the result that closes stdin.
        self._stdin_lock = threading.Lock()
        # The turn's quick helpers. The agent's call that starts one is held until its helper
        # started (then this block shows it) or the app refused it (then it is an ordinary call).
        self.helpers = quick_helper.Tracker(self._on_helper)
        self._agent_calls: dict[str, dict[str, Any]] = {}
        self._helper_blocks: dict[str, dict[str, Any]] = {}

    def attach_stdin(self, writer: Any) -> None:
        self.stdin_writer = writer
        line, self.pending_stdin = self.pending_stdin, ""
        if line:
            # Older cores call this before they read the CLI's output: never write here.
            threading.Thread(target=writer.write_line, args=(line,), daemon=True,
                             name=f"claude-stdin-{self.conv_id[:8]}").start()

    def close_stdin(self) -> None:
        writer, self.stdin_writer = self.stdin_writer, None
        if writer is not None:
            try:
                writer.close()
            except Exception:
                pass

    def send_user_message(self, steer_id: str, text: str) -> bool:
        """The person's message as a real user message in this turn: Claude reads it at its next
        step, or right after its answer. False: not now (starting, stopping, stdin closed)."""
        with self._stdin_lock:
            writer = self.stdin_writer
            if writer is None or not self.takes_messages or not self.ducky_connected or self._stopping:
                return False
            message_id = str(uuid.uuid4())
            self._unread[message_id] = (steer_id, text)
            if writer.write_line(_stream_json_user_line(text, message_id)):
                self._let_the_agent_read()
                return True
            self._unread.pop(message_id, None)
            return False

    def _let_the_agent_read(self) -> None:
        """An agent that waits for its helpers reads nothing: they go on in the background, so the
        person's message is read now, and the CLI wakes the agent when each is done. Under the lock."""
        if self._unread and self.stdin_writer is not None and self.helpers.waited_for():
            self.stdin_writer.write_line(_control_line({"subtype": "background_tasks"}))

    def stop_helpers(self, helper_id: str = "") -> bool:
        """End one working helper (or, without an id, all): at once, and nothing else stops."""
        writer, ids = self.stdin_writer, [hid for hid in self.helpers.working() if helper_id in ("", hid)]
        if writer is None or not ids:
            return False
        return all([writer.write_line(_control_line({"subtype": "stop_task", "task_id": hid})) for hid in ids])

    def take_back_messages(self) -> list[str]:
        """Stop: the ids of the messages Claude has not read, which must not start work any more."""
        with self._stdin_lock:
            self._stopping = True
            unread, self._unread = list(self._unread), {}
            return unread

    def _on_replayed(self, message_id: str) -> None:
        """Claude read a user message. The turn's own prompt comes back too; only the person's count."""
        with self._stdin_lock:
            steer_id, text = self._unread.pop(message_id, ("", ""))
        if not text:
            return
        self.saw_work = self.saw_model_work = True
        self.flush_stream()
        self._flush_segments()
        after = next((b["id"] for b in reversed(self.blocks) if b.get("type") == "tool_call"), "")
        self.blocks.append({"type": "user", "text": text, "after": after})
        self._emit({"type": "user_steered", "steer_id": steer_id, "text": text})

    def stdout_empty(self) -> bool:
        return not self.saw_json

    # ── delta coalescing ────────────────────────────────────────────────

    _FLUSH_CHARS = 800
    _FLUSH_SECS = 0.16

    def _queue_delta(self, kind: str, text: str) -> None:
        if kind != self._delta_kind:
            self.flush_stream()
            self._delta_kind = kind
        self._delta_buf.append(text)
        now = time.monotonic()
        if (
            sum(len(t) for t in self._delta_buf) >= self._FLUSH_CHARS
            or now - self._delta_last_flush >= self._FLUSH_SECS
        ):
            self.flush_stream()

    def flush_stream(self) -> None:
        """Push buffered text/thinking as one event (ordering-safe before tools)."""
        if not self._delta_buf:
            self._delta_last_flush = time.monotonic()
            return
        text = "".join(self._delta_buf)
        self._delta_buf = []
        self._delta_last_flush = time.monotonic()
        self._emit({"type": self._delta_kind, "text": text})

    # ── persisted blocks (embedded-agent format) ────────────────────────

    def _add_thinking(self, text: str) -> None:
        if not self._seg_thinking:
            self._thinking_started = time.monotonic()
        self._seg_thinking.append(text)

    def _take_thinking(self) -> None:
        thinking = "".join(self._seg_thinking).strip()
        if thinking:
            ms = int((time.monotonic() - self._thinking_started) * 1000)
            self.blocks.append({"type": "thinking", "text": thinking, "duration_ms": max(ms, 1)})
        self._seg_thinking = []

    def _flush_segments(self) -> None:
        """Move buffered reasoning/narration into blocks (a tool call follows)."""
        self._take_thinking()
        text = "".join(self._seg_text).strip()
        if text:
            self.blocks.append({"type": "text", "text": text})
        self._seg_text = []

    def trailing_text(self) -> str:
        """Narration after the last tool call — the turn's final answer text."""
        return "".join(self._seg_text).strip()

    def finalize_blocks(self) -> list[dict[str, Any]]:
        """Blocks to persist. Trailing thinking joins them; trailing text stays
        out — it becomes the message content, like the embedded final step."""
        self._take_thinking()
        return self.blocks

    # ── tool chip pairing ───────────────────────────────────────────────

    def _push_tool_start(self, tool_id: str) -> None:
        self.flush_stream()
        info = self._tools.get(tool_id) or {}
        name = str(info.get("name") or "tool")
        self._emit(
            {
                "type": "tool",
                "text": f"⚙ {name}",
                "tool": {"name": name, "arguments": info.get("arguments") or {}, "status": "pending"},
            }
        )
        self._shown_tool = tool_id

    def _push_tool_done(self, tool_id: str, *, failed: bool, result_text: str) -> None:
        self.flush_stream()
        info = self._tools.pop(tool_id, None) or {}
        name = str(info.get("name") or "tool")
        args = info.get("arguments") or {}
        if not isinstance(args, dict):
            args = {}
        started = float(info.get("started_at") or 0.0)
        ended = float(info.get("ended_at") or 0.0) or time.monotonic()
        ms = max(1, int(round((ended - started) * 1000))) if started > 0 else 0
        status = "error" if failed else "success"
        tool_payload: dict[str, Any] = {
            "name": name,
            "arguments": args,
            "status": status,
            "durationMs": ms,
            "result": result_text,
            "hint": "",
        }
        if not failed:
            try:
                try:
                    from backend.plugin_api import file_edit_meta_for_stream
                except ImportError:  # app older than backend.plugin_api
                    from frontend.ui_web.verse_editor.agent_sync import file_edit_meta_for_stream

                file_edit = file_edit_meta_for_stream(name, args, result_text)
                if file_edit:
                    tool_payload["fileEdit"] = file_edit
            except Exception:
                pass
        self.blocks.append(
            {
                "type": "tool_call",
                "id": tool_id,
                "name": name,
                "arguments": args,
                "started": float(info.get("started_wall") or 0.0),
                "duration_ms": ms,
                "result": {"ok": not failed, "data": result_text, "hint": ""},
                "status": status,
                **({"file_edit": tool_payload["fileEdit"]} if "fileEdit" in tool_payload else {}),
            }
        )
        self._emit(
            {
                "type": "tool_done",
                "text": f"⚙ {name} · {status}" + (f" · {ms}ms" if ms else ""),
                "success": not failed,
                "tool": tool_payload,
            }
        )

    def _resolve_tool(self, tool_id: str, *, failed: bool, result_text: str) -> None:
        if tool_id == self._shown_tool:
            self._push_tool_done(tool_id, failed=failed, result_text=result_text)
            self._shown_tool = None
            self._show_next_queued()
        elif tool_id in self._tool_queue:
            # Resolved before the open chip: hold the result until its turn. Opening
            # it now would put its chip between the open chip and that chip's result,
            # and the open chip would spin forever (the UI pairs positionally).
            self._tools[tool_id]["held"] = (failed, result_text)
            self._tools[tool_id]["ended_at"] = time.monotonic()

    def _show_next_queued(self) -> None:
        """Open the next queued chip; close it at once when its result already arrived."""
        while self._shown_tool is None and self._tool_queue:
            tool_id = self._tool_queue.pop(0)
            self._push_tool_start(tool_id)
            held = self._tools.get(tool_id, {}).get("held")
            if held:
                self._push_tool_done(tool_id, failed=held[0], result_text=held[1])
                self._shown_tool = None

    # ── quick helpers ───────────────────────────────────────────────────

    def _on_helper(self, helper: dict[str, Any]) -> None:
        """A helper started, made a step or ended: its row in the chat and its block in the saved turn."""
        block = self._helper_blocks.get(helper["call_id"])
        started, over = block is None, helper["state"] != "working"
        if block is None:
            self.flush_stream()
            self._flush_segments()
            block = {
                "type": "tool_call", "id": helper["call_id"], "name": "Agent",
                "arguments": {"description": helper["task"], "prompt": helper["prompt"]},
                "started": helper["started"], "duration_ms": 0, "status": "pending",
                "result": {"ok": False, "data": "", "hint": ""},
            }
            self._helper_blocks[helper["call_id"]] = block
            self.blocks.append(block)
        if over:
            ok = helper["state"] in ("done", "partial")
            block["status"] = "success" if ok else "cancelled" if helper["state"] == "stopped" else "error"
            block["duration_ms"] = int(helper["seconds"] * 1000)
            block["result"] = {"ok": ok, "data": helper["answer"], "hint": ""}
        block["helper"] = helper
        self._emit({"type": "helper", "helper": helper, "tool": {
            "id": block["id"], "name": block["name"], "arguments": block["arguments"], "status": block["status"],
            "durationMs": block["duration_ms"], "result": block["result"]["data"], "hint": ""}})
        if started or over:
            self._helper_status()

    def _helper_status(self) -> None:
        count = len(self.helpers.working())
        if count:
            self._emit({"type": "status", "text": f"Working with {count} quick helper{'s' if count > 1 else ''}", "waiting": "tool"})

    def _end_agent_call(self, tool_id: str, *, failed: bool, result_text: str) -> None:
        """The answer to a call that starts a helper. A helper that started tells its own end."""
        call = self._agent_calls.pop(tool_id)
        if tool_id in self._helper_blocks:
            return
        self._tools[tool_id] = call
        if self._shown_tool is None:
            self._push_tool_start(tool_id)
        else:
            self._tool_queue.append(tool_id)
        self._resolve_tool(tool_id, failed=failed, result_text=result_text)

    def finish_unresolved_tools(self, *, cancelled: bool) -> None:
        """Turn ended with chips still open — close them so nothing spins forever."""
        self.helpers.end_all("stopped" if cancelled else "failed")
        note = "Cancelled before the tool finished." if cancelled else "Turn ended before the tool reported a result."
        leftovers = ([self._shown_tool] if self._shown_tool else []) + list(self._tool_queue)
        self._tool_queue = []
        for tool_id in leftovers:
            if tool_id is None or tool_id not in self._tools:
                continue
            if tool_id != self._shown_tool:
                self._push_tool_start(tool_id)
            held = self._tools[tool_id].get("held")
            failed, text = held if held else (True, note)
            self._push_tool_done(tool_id, failed=failed, result_text=text)
            self._shown_tool = None

    def _emit(self, event: dict[str, Any]) -> None:
        event.setdefault("conv_id", self.conv_id)
        if self.run_id:
            event.setdefault("run_id", self.run_id)
        self.push(event)

    def on_line(self, line: str) -> None:
        if not line.startswith("{"):
            self.saw_work = self.saw_work or bool(line.strip())
            return
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            self.saw_work = True
            return
        if not isinstance(data, dict):
            self.saw_work = True
            return
        self.saw_json = True
        sid = str(data.get("session_id") or "")
        if sid:
            self.session_id = sid
        model = str(data.get("model") or "")
        if model:
            self.model = model
        kind = str(data.get("type") or "")
        if kind == "user" and data.get("isReplay"):
            self._on_replayed(str(data.get("uuid") or ""))  # our own words back, no work of Claude's
            return
        if kind == "command_lifecycle":
            return  # the CLI's own message queue
        if kind != "result" and not (kind == "system" and data.get("subtype") == "init"):
            self.saw_work = True
        message = data.get("message")
        if kind in ("stream_event", "user") or (
            kind == "assistant" and not (isinstance(message, dict) and message.get("model") == "<synthetic>")
        ):
            self.saw_model_work = True
        if kind == "system":
            subtype = str(data.get("subtype") or "")
            if self.helpers.on_task(subtype, data):
                if subtype == "task_started":
                    with self._stdin_lock:
                        self._let_the_agent_read()  # a message came in just before
                return
            if subtype == "init":
                if self.usage:
                    self._keep_answer()  # the CLI goes on after an answer: a helper reported back
                model = str(data.get("model") or self.model or "").strip()
                if self.require_ducky:
                    servers = data.get("mcp_servers")
                    self.ducky_connected = isinstance(servers, list) and any(
                        isinstance(server, dict) and server.get("name") == "uefn"
                        and server.get("status") == "connected" for server in servers
                    )
                    self.ducky_connection_failed |= not self.ducky_connected
                # Only a connected uefn entry establishes this session's readiness.
                text = f"Claude Code initialized · {model}" if model else "Claude Code initialized…"
                self._emit({"type": "status", "text": text})
            elif subtype == "status" and data.get("status") == "compacting":
                # The CLI summarizes a conversation (it reached its size limit, or /compact):
                # about a minute with no other output (Nov 2026: 44 times in three days, the
                # chat showed only a counter). "waiting" keeps the line up, with its time,
                # until the next event (its word names the wait for the app's own records);
                # a second init and compact_boundary follow when done.
                self._emit({"type": "status", "text": COMPACTING, "waiting": "compacting"})
            elif subtype == "compact_boundary":
                meta = data.get("compact_metadata")
                self.compacted = dict(meta) if isinstance(meta, dict) else {}
                status, note = compaction_note(meta)
                self._emit({"type": "status", "text": status})
                if note:
                    # Kept in the reply where it happened: a status line is gone when the turn ends.
                    self.flush_stream()
                    self._emit({"type": "text_delta", "text": note})
            return
        if self.require_ducky and (not self.ducky_connected or self.ducky_connection_failed) and kind != "result":
            return
        if self.helpers.on_message(data):
            return
        if kind == "stream_event":
            self._on_stream_event(data.get("event") or {})
        elif kind == "assistant":
            self._on_assistant(data.get("message") or {})
        elif kind == "user":
            self._on_tool_results(data.get("message") or {})
        elif kind == "result":
            self._on_result(data)

    def _input_progress(self, force: bool = False) -> None:
        """Status line while the model streams a tool call's input (a big file can take minutes)."""
        now = time.monotonic()
        if not force and now - self._input_last_emit < 1.0:
            return
        self._input_last_emit = now
        self.flush_stream()
        size = self._input_chars
        amount = f"{size / 1024:.1f} KB" if size >= 1024 else f"{size} chars"
        self._emit({"type": "status", "text": f"Writing {self._input_tool} · {amount}"})

    def _on_stream_event(self, event: dict[str, Any]) -> None:
        etype = str(event.get("type") or "")
        if etype == "message_start":
            self._saw_text_delta = False
            self._saw_thinking_delta = False
            return
        if etype == "content_block_start":
            block = event.get("content_block") or {}
            if block.get("type") == "tool_use":
                self._input_tool = str(block.get("name") or "tool").removeprefix("mcp__uefn__")
                self._input_chars = 0
                self._input_progress(force=True)
            return
        if etype != "content_block_delta":
            return
        delta = event.get("delta") or {}
        dtype = str(delta.get("type") or "")
        if dtype == "input_json_delta":
            self._input_chars += len(str(delta.get("partial_json") or ""))
            self._input_progress()
        elif dtype == "text_delta":
            text = str(delta.get("text") or "")
            if text:
                self._saw_text_delta = True
                self.streamed_text.append(text)
                self._seg_text.append(text)
                self._queue_delta("text_delta", text)
        elif dtype == "thinking_delta":
            text = str(delta.get("thinking") or "")
            if text:
                self._saw_thinking_delta = True
                self._add_thinking(text)
                self._queue_delta("thinking", text)

    def _on_assistant(self, message: dict[str, Any]) -> None:
        model = str(message.get("model") or "")
        if model:
            self.model = model
        self._ingest_step_usage(message)
        for block in message.get("content") or []:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "text" and not self._saw_text_delta:
                # Old CLI without --include-partial-messages: no deltas arrive,
                # so capture narration from the full message for the blocks.
                txt = str(block.get("text") or "")
                if txt:
                    self._seg_text.append(txt)
            elif btype == "thinking" and not self._saw_thinking_delta:
                # No thinking_delta carried it (summary-only or old CLI): show it live too.
                txt = str(block.get("thinking") or "")
                if txt:
                    self._add_thinking(txt)
                    self._queue_delta("thinking", txt)
            elif btype == "tool_use":
                # This message's narration precedes its tool calls in the stream.
                self._flush_segments()
                tid = str(block.get("id") or "") or f"tool-{len(self._tools)}"
                call = {
                    "name": str(block.get("name") or "tool"),
                    "arguments": block.get("input") if isinstance(block.get("input"), dict) else {},
                    "started_at": time.monotonic(),
                    "started_wall": time.time(),
                }
                if call["name"] in ("Agent", "Task"):
                    self._agent_calls[tid] = call
                    continue
                self._tools[tid] = call
                if self._shown_tool is None:
                    self._push_tool_start(tid)
                else:
                    self._tool_queue.append(tid)

    def _on_tool_results(self, message: dict[str, Any]) -> None:
        content = message.get("content")
        if not isinstance(content, list):
            return
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "tool_result":
                continue
            tid = str(block.get("tool_use_id") or "")
            if tid in self._agent_calls:
                self._end_agent_call(tid, failed=bool(block.get("is_error")), result_text=_tool_result_to_text(block.get("content")))
                continue
            if not tid or tid not in self._tools:
                continue
            self._resolve_tool(
                tid,
                failed=bool(block.get("is_error")),
                result_text=_tool_result_to_text(block.get("content")),
            )

    @staticmethod
    def _step_window_tokens(usage: dict[str, Any]) -> int:
        """Context window for one API step (fresh input + both cache tiers)."""
        inp = int(usage.get("input_tokens") or 0)
        cache_read = int(
            usage.get("cache_read_input_tokens") or usage.get("cache_read_tokens") or 0
        )
        cache_write = int(
            usage.get("cache_creation_input_tokens") or usage.get("cache_write_tokens") or 0
        )
        return max(0, inp + cache_read + cache_write)

    def _ingest_step_usage(self, message: dict[str, Any]) -> None:
        """Track last per-step window; skip duplicate ids (parallel tool batches)."""
        usage = message.get("usage")
        if not isinstance(usage, dict) or not usage:
            return
        msg_id = str(message.get("id") or "").strip()
        if msg_id:
            if msg_id in self._seen_usage_ids:
                return
            self._seen_usage_ids.add(msg_id)
        window = self._step_window_tokens(usage)
        if window > 0:
            self._last_step_context_tokens = window
            # Ducky's mid-turn context checkpoint reads it; the runner keeps it off the panel.
            self._emit({"type": "context_tokens", "tokens": window})
        ttl = prompt_cache_ttl_s(usage.get("cache_creation"))
        if ttl:
            self._cache_ttl_s = ttl
        if int(usage.get("cache_read_input_tokens") or 0) or int(usage.get("cache_creation_input_tokens") or 0):
            self._cache_used_at = time.time()

    @staticmethod
    def _valid_capacity(value: Any) -> bool:
        """Only nonnegative integral JSON numbers are known capacity metadata.

        Do not coerce strings, booleans or compound values: an unfamiliar shape
        is uncertainty about work, even under a familiar capacity key.
        """
        if type(value) is int:
            return value >= 0
        return (type(value) is float and math.isfinite(value)
                and value >= 0 and value.is_integer())

    @staticmethod
    def _context_limit_from_result(data: dict[str, Any]) -> int | None:
        """Pull contextWindow from result.modelUsage / model_usage when present."""
        best = 0
        for container in ("modelUsage", "model_usage"):
            model_usage = data.get(container)
            if not isinstance(model_usage, dict):
                continue
            for entry in model_usage.values():
                if not isinstance(entry, dict):
                    continue
                for key in ("contextWindow", "context_window"):
                    value = entry.get(key)
                    if _StreamState._valid_capacity(value):
                        best = max(best, int(value))
        return best or None

    def _keep_answer(self) -> None:
        """The CLI goes on in this run: the answer it just gave stays in the chat."""
        if not self._seg_text and self.final_text:
            self._seg_text.append(self.final_text)
        self._flush_segments()
        self.final_text = ""

    def _on_result(self, data: dict[str, Any]) -> None:
        # The CLI exits only on stdin EOF once its result is out: close it even if parsing fails.
        # ponytail: no 5 s fallback timer, close() always marks the writer closed; core closes on exit/cancel.
        goes_on = False
        try:
            before = self.usage
            self._parse_result(data)
            if before:
                # Each answer's result counts only its own tokens and turns; the cost is the run's so far.
                for key in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "num_turns"):
                    self.usage[key] += before[key]
            with self._stdin_lock:
                goes_on = bool(self._unread or self.helpers.working()) and not self.is_error and not self._stopping
                if not goes_on:
                    self.takes_messages = False
            if goes_on:
                # A message came in during the answer, or a helper still works in the background:
                # the CLI answers it next, in this same run.
                self._keep_answer()
                self._helper_status()
            elif not self.is_error:
                # The reply is whole here, but the turn ends only when the CLI has exited
                # (seconds later, after stdin closes): say so instead of leaving the last
                # "Thinking" or tool line on screen as if work went on.
                self._emit({"type": "status", "text": "Finishing up"})
        finally:
            if not goes_on:
                self.stop_helpers()  # after an error the CLI would first wait for them
                self.close_stdin()

    def _parse_result(self, data: dict[str, Any]) -> None:
        # Retry evidence is sticky and separate from displayed usage totals.
        # Retain it before presentation or parsing can fail in the callback.
        self.saw_work = self.saw_work or self._result_has_work(data)
        self.flush_stream()
        subtype = str(data.get("subtype") or "")
        self.is_error = bool(data.get("is_error")) or subtype.startswith("error")
        text = data.get("result")
        if isinstance(text, str) and text.strip():
            self.final_text = text.strip()
        if self.is_error and not self.error_text:
            # The CLI puts the real reason (e.g. "No conversation found with session ID") in errors.
            errors = data.get("errors")
            detail = "; ".join(str(e) for e in errors if e) if isinstance(errors, list) else ""
            self.error_text = self.final_text or detail or subtype or "Claude Code turn failed"
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        inp = int(usage.get("input_tokens") or 0)
        cache_read = int(usage.get("cache_read_input_tokens") or 0)
        cache_write = int(usage.get("cache_creation_input_tokens") or 0)
        out = int(usage.get("output_tokens") or 0)
        cost = data.get("total_cost_usd")
        # Billing totals stay cumulative from result.usage; context window is the
        # last assistant step (falls back to an anti-double-count estimate).
        if self._last_step_context_tokens > 0:
            context_tokens = self._last_step_context_tokens
        else:
            try:
                from backend.plugin_api import estimate_context_window_tokens
            except ImportError:  # app older than backend.plugin_api
                from frontend.ui_web.token_usage import estimate_context_window_tokens

            context_tokens = estimate_context_window_tokens(
                inp,
                cache_read,
                cache_write,
                num_turns=int(data.get("num_turns") or 0),
            )
        payload: dict[str, Any] = {
            "input_tokens": inp,
            "output_tokens": out,
            "cache_read_tokens": cache_read,
            "cache_write_tokens": cache_write,
            "context_tokens": context_tokens,
            "cost_usd": float(cost) if isinstance(cost, (int, float)) else None,
            "num_turns": int(data.get("num_turns") or 0),
            "model": self.model,
        }
        limit = self._context_limit_from_result(data)
        if limit is not None:
            payload["context_limit"] = limit
            if self.model:
                _MODEL_WINDOWS[str(self.model)] = int(limit)
        if self._cache_used_at:
            # Each hit restarts the timer at the tier it was written with; 5 min is the default.
            payload["cache_expires_at"] = self._cache_used_at + (self._cache_ttl_s or 300)
        self.usage = payload

    @staticmethod
    def _result_has_work(data: dict[str, Any]) -> bool:
        """Conservative, fixed-depth inspection; never synthesize billing totals."""
        limits = {"contextWindow", "context_window", "maxOutputTokens", "max_output_tokens"}

        def nonzero(value: Any) -> bool:
            if isinstance(value, str):
                return value.strip() not in ("", "0", "0.0")
            return bool(value)

        def record_has_work(record: Any) -> bool:
            if not isinstance(record, dict):
                return nonzero(record)
            # Unknown nonempty counters/shapes mean uncertain work. Do not
            # recurse into arbitrary payloads or mistake capacity for usage.
            return any(
                not _StreamState._valid_capacity(value) if key in limits else nonzero(value)
                for key, value in record.items()
            )

        if record_has_work(data.get("usage")) or any(nonzero(data.get(key)) for key in (
            "num_turns", "numTurns", "total_cost_usd", "costUSD", "cost_usd",
        )):
            return True
        for key in ("modelUsage", "model_usage"):
            models = data.get(key)
            if isinstance(models, dict):
                if any(record_has_work(record) for record in models.values()):
                    return True
            elif nonzero(models):
                return True
        return False


class ClaudeCodeAdapter:
    id = "claude_code"
    label = "Claude Code"
    capabilities = CodingAgentCapabilities(
        terminal_agent=True,
        chat_api=False,
        a2a=True,
        mcp_inject=True,
        needs_api_key=False,
        needs_cli=True,
        resume=True,
        **({"supported_modes": ("agent", "ask", "plan")} if "supported_modes" in _CAPABILITY_PARAMETERS else {}),
    )

    def request_stop(self, conv_id: str) -> bool:
        """Stop asks first: Claude's interrupt over the turn's open stdin.

        Claude answers with a ``result``, which closes stdin and ends the turn; core kills
        after its grace if not. False (stdin already closed, older core) = kill at once.
        """
        try:
            from backend.plugin_api import proc_exec
        except ImportError:  # app older than backend.plugin_api
            from backend.agent.coding_agents import proc_exec

        get_writer = getattr(proc_exec, "get_stdin_writer", None)
        writer = get_writer(conv_id) if get_writer else None
        if writer is None:
            return False
        state = _LIVE.get(conv_id)
        for message_id in state.take_back_messages() if state is not None else ():
            # Else the CLI starts on a message it still holds right after the interrupt.
            writer.write_line(_control_line({"subtype": "cancel_async_message", "message_uuid": message_id}))
        if state is not None:
            state.stop_helpers()  # the interrupt ends the agent, not a helper in the background
        return writer.write_line(_control_line({"subtype": "interrupt"}))

    def stop_helper(self, conv_id: str, helper_id: str) -> bool:
        """The person stopped one quick helper: the agent hears it and goes on."""
        state = _LIVE.get(conv_id)
        return state is not None and bool(helper_id) and state.stop_helpers(helper_id)

    def send_user_message(self, conv_id: str, steer_id: str, text: str) -> bool:
        """The person wrote mid-turn: a real user message for the running turn, which answers with
        ``user_steered`` once Claude read it. Dec 22 2026: put in a tool result, Opus 5.6 took
        the person's words for a prompt injection and ignored them. False = core's old way."""
        state = _LIVE.get(conv_id)
        return state is not None and state.send_user_message(steer_id, text)

    def detect(self, settings: Any) -> CodingAgentInfo:
        cfg = coding_agent_cfg(settings, self.id)
        enabled = bool(cfg.get("enabled", True))
        override = str(cfg.get("cli_path") or "")
        path = resolve_claude_bin(override)
        default_args = str(cfg.get("default_args") or "")
        logged_in: bool | None = None
        if path:
            from .cli_update import read_cli_version, status_text

            logged_in = is_claude_logged_in(override or path)
            ver = _VERSIONS[path] = read_cli_version(path)
            extra = status_text()
            status = f"Found: {path}"
            if ver:
                status += f" · v{ver}"
            status += " · logged in" if logged_in else " · not logged in (chat will prompt)"
            if extra and extra not in status:
                status += f" · {extra}"
            available = enabled
        else:
            # Setup's Check lands here: start the install (a failed one retries after 2 min).
            from .cli_update import install_in_background, install_state

            install_in_background(retry_after_s=120.0)
            state = install_state()
            if state.get("pending"):
                status = "Installing Claude Code CLI… press Check again in a minute."
            else:
                status = str(state.get("error") or "") or _claude_code_missing_status()
            available = False
        info = CodingAgentInfo(
            id=self.id,
            label=self.label,
            enabled=enabled,
            available=available,
            status=status,
            cli_path=path or override,
            default_args=default_args,
            capabilities=self.capabilities,
            models=claude_code_model_rows(),
        )
        # Set as an attribute (not a ctor kwarg) so older app builds without the
        # field still load this plugin; new builds serialize it as `logged_in`.
        info.logged_in = logged_in  # type: ignore[attr-defined]
        return info

    def launch(
        self,
        *,
        prompt: str,
        system_prompt: str,
        cwd: str,
        conv_id: str,
        model: str,
        mcp_config_path: str,
        extra_args: str,
        cli_path: str,
        env: dict[str, str],
        push: Any,
        session_id: str = "",
        run_id: str = "",
        cancel: threading.Event | None = None,
        timeout_s: float = 0.0,
        image_paths: list[str] | None = None,
        mode: str = "agent",
    ) -> CodingAgentLaunchResult:
        try:
            mode = normalize_coding_mode(mode)
        except ValueError:
            return _launch_result(
                ok=False, status="error", error="Invalid Claude Code Ducky mode.",
                upstream_session_id=session_id, requested_mode="", effective_mode="",
            )
        original_push = push

        def push(event: dict[str, Any]) -> None:
            original_push({**event, "requested_mode": mode, "effective_mode": ""})

        def with_mode(result: CodingAgentLaunchResult) -> CodingAgentLaunchResult:
            if "requested_mode" in _RESULT_PARAMETERS:
                result.requested_mode = mode
            if "effective_mode" in _RESULT_PARAMETERS:
                result.effective_mode = mode if result.ok and result.status not in ("cancelled", "timeout") else ""
            return result

        def cancelled() -> bool:
            return cancel is not None and cancel.is_set()

        if cancel is not None and cancel.is_set():
            return with_mode(_launch_result(
                ok=False, status="cancelled", error="Cancelled", upstream_session_id=session_id,
            ))
        try:
            config_valid = _valid_ducky_mcp_config(mcp_config_path)
        except Exception:
            # Configuration and filesystem errors can contain credentials or
            # private paths. Do not expose their text; preserve BaseException.
            config_valid = False
        if cancel is not None and cancel.is_set():
            return with_mode(_launch_result(
                ok=False, status="cancelled", error="Cancelled", upstream_session_id=session_id,
            ))
        if not config_valid:
            return with_mode(_launch_result(
                ok=False,
                status="error",
                error="Ducky tools unavailable: invalid or unreadable MCP configuration.",
                upstream_session_id=session_id,
            ))
        model_id = (model or "").strip()
        if not model_id or model_id.lower() == "default":
            return with_mode(_launch_result(
                ok=False,
                error=(
                    "No Claude Code model selected. Pick a model for this chat or Ducky profile."
                ),
                status="error", upstream_session_id=session_id,
            ))
        binary = resolve_claude_bin(cli_path) or "claude"
        try:
            from backend.plugin_api import PanelSettings
        except ImportError:  # app older than backend.plugin_api
            from frontend.settings import PanelSettings

        cfg = coding_agent_cfg(PanelSettings.load(), self.id)
        images = list(image_paths or [])
        full_prompt = prompt + _image_prompt_suffix(images)
        if mode in ("ask", "plan"):
            instruction = (
                "Ducky Ask mode: answer the question using read-only tools. Do not change files."
                if mode == "ask" else
                "Ducky Plan mode: inspect using read-only tools, then create or update the plan "
                "with Ducky's ducky_create_plan / ducky_plan_update_node tools. "
                "Do not write a local plan file or implement the plan."
            )
            full_prompt = instruction + "\n\n" + full_prompt
        image_dirs = _with_chat_captures(claude_extra_dirs(cwd, images), conv_id)

        # System prompt + user paste must NOT go on Windows argv/env (WinError 206).
        try:
            from backend.plugin_api import write_prompt_file
        except ImportError:  # app older than backend.plugin_api
            from backend.agent.coding_agents.mcp_inject import write_prompt_file

        helper_file = _helper_file(binary, mcp_config_path)
        if helper_file:
            system_prompt = f"{(system_prompt or '').rstrip()}\n\n{quick_helper.RULE}".lstrip()
        sys_path = (
            write_prompt_file(system_prompt, conv_id=f"{conv_id}-sys")
            if (system_prompt or "").strip()
            else None
        )
        try:
            argv = build_claude_argv(
                binary=binary,
                prompt="",
                system_prompt="",
                system_prompt_file=str(sys_path) if sys_path else "",
                prompt_via_stdin=True,
                model=model,
                mcp_config_path=mcp_config_path,
                extra_args=extra_args,
                session_id=session_id,
                permission_mode=_chat_permission_mode(conv_id, str(cfg.get("permission_mode") or "acceptEdits")),
                read_only=mode in ("ask", "plan"),
                image_dirs=image_dirs,
                auto_compact_window=capped_compact_window(auto_compact_window(), _MODEL_WINDOWS.get(model_id, 0)),
                helper_file=helper_file,
            )
            # Core picked the account (its CLAUDE_CONFIG_DIR is in env): the picked one, or the
            # next while that one is at its plan limit.
            accounts_on = failover.in_play()
            account = failover.current_account() if accounts_on else ""
            run_env = env
            if accounts_on:
                failover.gather_session(session_id, failover.config_dir(account))
                picked = failover.picked_account(conv_id)
                if account != picked:
                    push({"type": "status", "text": _switch_text(picked, account), "conv_id": conv_id, "run_id": run_id})
            switched_account = False
            tools_retried = False
            # Core asks for this when the session is big and its prompt cache has expired.
            if session_id and env.get("DUCKY_COMPACT_FIRST") == "1" and not cancelled():
                compacted = _compact_cold_session(argv, cwd=cwd, env=run_env, conv_id=conv_id, run_id=run_id,
                                                  push=push, cancel=cancel)
                if compacted:
                    at = argv.index("--resume") + 1
                    argv = [*argv[:at], compacted, *argv[at + 1:]]
                    session_id = compacted
            # The transcript before this turn, for a replay on the next account.
            session_before = failover.session_snapshot(session_id, failover.config_dir(account)) if accounts_on else {}
            stdin_payload = full_prompt
            if "--input-format" in argv and _KEEP_STDIN_OPEN:
                argv.insert(argv.index("--input-format") + 2, _REPLAY_FLAG)
            updated = False
            quick_retried = False
            attempts = 0
            previous_result = None
            while True:
                # A cancellation observed between attempts returns the original
                # finalized outcome; it does not relabel an unrelated error.
                if cancelled():
                    return previous_result if previous_result is not None else with_mode(_launch_result(
                        ok=False, status="cancelled", error="Cancelled", upstream_session_id=session_id,
                    ))
                state = _StreamState(conv_id, run_id, push, require_ducky=True)
                stream_input = "--input-format" in argv
                stdin_data: str | None = _stream_json_user_line(stdin_payload) if stream_input else stdin_payload
                stdin_kw: dict[str, Any] = {}
                if stream_input and _KEEP_STDIN_OPEN:
                    stdin_kw = {"keep_stdin_open": True, "on_stdin_writer": state.attach_stdin}
                    state.takes_messages = _REPLAY_FLAG in argv
                    if not _CORE_FEEDS_STDIN_LATE:
                        state.pending_stdin, stdin_data = stdin_data or "", None
                _LIVE[conv_id] = state
                attempts += 1
                attempt_started = time.monotonic()
                proc = run_streaming_process(
                    argv=argv, cwd=cwd, env_extra=claude_env(run_env, helpers=bool(helper_file)), conv_id=conv_id,
                    on_line=state.on_line, timeout_s=timeout_s, cancel=cancel,
                    stdin_data=stdin_data, **stdin_kw,
                )
                state.close_stdin()
                # Finalize every attempt before inspecting any retry marker.
                state.flush_stream()
                state.finish_unresolved_tools(cancelled=proc.cancelled)
                blocks = state.finalize_blocks()
                streamed = "".join(state.streamed_text).strip()
                reply = state.final_text or state.trailing_text() or ("" if blocks else streamed)
                result = finalize_cli_turn(
                    proc=proc, reply=reply, streamed=bool(streamed) or bool(blocks), blocks=blocks,
                    session_id=session_id, new_session=state.session_id or session_id,
                    usage=state.usage, agent_label="Claude Code", timeout_s=timeout_s,
                    error_text=state.error_text, stale_session_markers=("no conversation found",),
                )
                # Older shared finalizers omit usage on terminal/error outcomes.
                if state.usage and not result.usage:
                    result.usage = state.usage
                terminal = proc.cancelled or proc.timed_out or result.status in ("cancelled", "timeout")
                partial_failure = proc.returncode != 0 and not terminal and (
                    result.ok or blocks or streamed or (reply and not state.error_text)
                )
                if partial_failure:
                    # The shared legacy finalizer permits nonzero exits with a
                    # reply. Claude partial output does not prove completion.
                    result.ok = False
                    result.status = "error"
                    # Nov 9 2026: crashes after tools said nothing more; the exit code and last stderr lines say why.
                    detail = exit_detail(proc, "Claude Code") if exit_detail else "Claude Code exited unsuccessfully"
                    result.error = f"{detail}\n\nPartial output was retained; review it before retrying."
                    result.output_tail = ""
                if not terminal and (state.ducky_connection_failed or (proc.returncode == 0 and not state.ducky_connected)):
                    if not tools_retried and not cancelled():
                        # Nov 7 2026: a burst of chats died in ~3 s with uefn=failed at init while the
                        # shared tool server restarted. Wait for it and run the same turn once more.
                        tools_retried = True
                        push({"type": "status", "conv_id": conv_id, "run_id": run_id,
                              "text": "Ducky's tools didn't connect — waiting for them and trying again…"})
                        _wait_for_ducky_tools(cancel)
                        continue
                    result.ok = False
                    result.status = "error"
                    result.error = "Ducky's tools didn't connect"
                    result.reply_text = ""
                    result.blocks = []
                    result.streamed = False
                    result.output_tail = ""
                    return with_mode(result)
                result = with_mode(result)
                previous_result = result
                quiet = _quiet_attempt(state, blocks, streamed)
                if (session_id and quiet and not terminal and not result.ok and "--resume" in argv
                        and "no conversation found" in (state.error_text or "").lower()):
                    # The saved session is gone: run this turn in a fresh one instead of failing every turn.
                    at = argv.index("--resume")
                    argv = argv[:at] + argv[at + 2:]
                    session_id, session_before = "", {}
                    push({"type": "status", "conv_id": conv_id, "run_id": run_id,
                          "text": "This chat's Claude Code session was missing, so it started a fresh one."})
                    continue
                if (session_id and not terminal and not result.ok and "--resume" in argv and not blocks
                        and not streamed and _TOO_LONG.search((state.error_text or result.error or "").lower())):
                    # The resumed session outgrew the model's window: every turn on it would fail the same way.
                    at = argv.index("--resume")
                    argv = argv[:at] + argv[at + 2:]
                    session_id, session_before = "", {}
                    stdin_payload = _FRESH_AFTER_TOO_LONG + stdin_payload
                    push({"type": "status", "conv_id": conv_id, "run_id": run_id,
                          "text": "This chat's Claude Code session got too long, so it started a fresh one."})
                    continue
                texts = (state.error_text, result.error, proc.stderr_tail)
                if quiet:
                    # Only Claude's own message came back; once the model ran, its prose may quote a limit.
                    texts += (state.final_text, state.trailing_text())
                if (not terminal and not cancelled() and (not result.ok or quiet)
                        and failover.is_usage_limit_error(*texts) and accounts_on):
                    failover.report_limit(account, failover.limit_reset_epoch(*texts))
                    other, other_env = (None, {}) if switched_account else failover.next_account(account, conv_id)
                    if other and quiet:
                        # Nothing ran yet: replay the same turn once, on core's next account.
                        if session_id:
                            failover.carry_session(session_id, failover.config_dir(account),
                                                   failover.config_dir(other), upto=session_before)
                        push({"type": "status", "text": _switch_text(account, other),
                              "conv_id": conv_id, "run_id": run_id})
                        account, run_env, switched_account = other, failover.run_env(env, other_env), True
                        continue
                    if other and not result.ok:
                        result.error = (
                            f"{result.error or 'Claude Code turn failed'}\n\n{failover.label(account)} is at its "
                            f"limit. Your next message will use {failover.label(other)}."
                        )
                        return result
                if terminal or partial_failure or cancelled() or result.ok:
                    return result
                # Streamed work, tokens or opaque stdout make replay uncertain.
                used_tokens = any(state.usage.get(k) for k in (
                    "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "num_turns", "cost_usd",
                ))
                if state.saw_work or blocks or streamed or used_tokens or (proc.raw_tail and not state.saw_json):
                    return result
                unknown = re.search(r"unknown option\s*:?\s*['\"]?(--[a-z0-9-]+)(?=['\"]|\s|$)", (proc.stderr_tail or "").lower())
                flag = unknown.group(1) if unknown else ""
                if proc.returncode != 0 and state.stdout_empty() and flag in argv:
                    if flag == "--append-system-prompt-file" and sys_path is not None:
                        # Remove only this optional compatibility flag and its
                        # value; preserve all other policy/MCP/session arguments.
                        index = argv.index(flag)
                        argv = argv[:index] + argv[index + 2:]
                        stdin_payload = (
                            f"<ducky-system-prompt>\n{system_prompt.strip()}\n"
                            f"</ducky-system-prompt>\n\n{full_prompt}"
                        )
                        continue
                    if flag in ("--include-partial-messages", _REPLAY_FLAG):
                        argv = [arg for arg in argv if arg != flag]
                        continue
                    if flag == "--thinking-display":
                        index = argv.index(flag)
                        argv = argv[:index] + argv[index + 2:]
                        continue
                    if flag == "--input-format":
                        # Too old for stream-json input: plain prompt on stdin, closed after the write.
                        index = argv.index(flag)
                        argv = [arg for arg in argv[:index] + argv[index + 2:] if arg != _REPLAY_FLAG]
                        continue
                    if flag == "--tools":
                        # Too old for --tools: switch the same built-ins off by name.
                        index = argv.index(flag)
                        argv = argv[:index] + argv[index + 2:]
                        if "--disallowedTools" in argv:
                            at = argv.index("--disallowedTools") + 1
                            argv[at] = argv[at] + "," + NATIVE_TOOLS_DENY
                        else:
                            argv[index:index] = ["--disallowedTools", NATIVE_TOOLS_DENY]
                        continue
                from .cli_update import is_cli_too_old_error, update_claude_cli

                too_old = not updated and not cancelled() and is_cli_too_old_error(
                    result.error or "", result.reply_text or "", proc.stderr_tail, proc.raw_tail, state.error_text,
                )
                if not too_old and not cancelled() and result.status == "error" and not failover.is_usage_limit_error(*texts):
                    # Nov 9 2026: 115 Claude turns a day died within 10 s, before any tool call. Nothing
                    # ran, so the same turn is safe to start once more; a second failure says so.
                    # At most one extra launch per turn: never on top of a flag, update or session repair.
                    if attempts == 1 and time.monotonic() - attempt_started < _QUICK_RETRY_S:
                        quick_retried = True
                        push({"type": "status", "conv_id": conv_id, "run_id": run_id,
                              "text": "Claude Code stopped before it started — trying once more…"})
                        continue
                    if quick_retried:
                        result.error = f"{result.error or 'Claude Code failed'}\n\nIt failed the same way when Ducky tried again."
                if not too_old:
                    return result
                if cancelled():
                    return result
                push({
                    "type": "status",
                    "text": "Claude Code CLI is too old for this model — updating automatically…",
                    "conv_id": conv_id, "run_id": run_id,
                })
                if cancelled():
                    return result
                upd = update_claude_cli(binary)
                if cancelled():
                    return result
                if not upd.get("ok"):
                    result.error = (
                        (result.error or "") + "\n\nDucky tried to update Claude Code automatically and failed: "
                        + str(upd.get("error") or "unknown")
                    )
                    return result
                binary = resolve_claude_bin(cli_path) or str(upd.get("cli_path") or binary)
                if cancelled():
                    return result
                argv = [binary, *argv[1:]]
                updated = True
        finally:
            _LIVE.pop(conv_id, None)
            for path in (sys_path, Path(helper_file) if helper_file else None):
                if path is not None:
                    try:
                        path.unlink(missing_ok=True)
                    except OSError:
                        pass
