"""Hermes TokenWatch plugin.

Tracks request token usage from Hermes lifecycle hooks and can freeze
subsequent tool/gateway activity after configured limits are reached.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
import urllib.request
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

PLUGIN_ID = "tokenwatch"
CONFIG_ENV = "HERMES_TOKENWATCH_CONFIG"
STATE_ENV = "HERMES_TOKENWATCH_STATE"

DEFAULT_CONFIG: Dict[str, Any] = {
    "scope": "session",
    "limit_total_tokens": 0,
    "limit_input_tokens": 0,
    "limit_output_tokens": 0,
    "warning_levels": [0.5, 0.8, 0.95],
    "freeze_on_limit": False,
    "warn_on_predicted_limit": True,
    "notify_console": True,
    "notify_gateway": True,
    "notification_channel": "",
    "notification_platform": "",
    "notify_webhook_url": "",
    "inject_cli_interrupt_on_freeze": True,
    "interrupt_gateway_on_freeze": True,
}

_CTX: Any = None
_LAST_WARNED: Dict[str, set[str]] = {}
_LAST_GATEWAY: Any = None
_LAST_GATEWAY_SOURCE: Any = None


@dataclass
class UsageCounters:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    reasoning_tokens: int = 0
    total_tokens: int = 0
    request_count: int = 0

    def add(self, usage: Dict[str, Any]) -> None:
        input_tokens = _as_int(usage.get("input_tokens", usage.get("prompt_tokens", 0)))
        output_tokens = _as_int(usage.get("output_tokens", usage.get("completion_tokens", 0)))
        total_tokens = _as_int(usage.get("total_tokens", input_tokens + output_tokens))
        self.input_tokens += input_tokens
        self.output_tokens += output_tokens
        self.cache_read_tokens += _as_int(usage.get("cache_read_tokens", 0))
        self.cache_write_tokens += _as_int(usage.get("cache_write_tokens", 0))
        self.reasoning_tokens += _as_int(usage.get("reasoning_tokens", 0))
        self.total_tokens += total_tokens
        self.request_count += 1


@dataclass
class TokenWatchState:
    session_id: str = ""
    day: str = ""
    frozen: bool = False
    freeze_reason: str = ""
    last_model: str = ""
    last_provider: str = ""
    last_platform: str = ""
    session: UsageCounters = field(default_factory=UsageCounters)
    daily: UsageCounters = field(default_factory=UsageCounters)
    all_time: UsageCounters = field(default_factory=UsageCounters)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "TokenWatchState":
        state = cls()
        state.session_id = str(data.get("session_id", ""))
        state.day = str(data.get("day", ""))
        state.frozen = bool(data.get("frozen", False))
        state.freeze_reason = str(data.get("freeze_reason", ""))
        state.last_model = str(data.get("last_model", ""))
        state.last_provider = str(data.get("last_provider", ""))
        state.last_platform = str(data.get("last_platform", ""))
        for name in ("session", "daily", "all_time"):
            raw = data.get(name, {})
            if isinstance(raw, dict):
                setattr(state, name, UsageCounters(**{
                    key: _as_int(raw.get(key, 0))
                    for key in UsageCounters.__dataclass_fields__
                }))
        return state


def register(ctx: Any) -> None:
    global _CTX
    _CTX = ctx
    ctx.register_hook("on_session_start", on_session_start)
    ctx.register_hook("pre_api_request", on_pre_api_request)
    ctx.register_hook("post_api_request", on_post_api_request)
    ctx.register_hook("pre_tool_call", on_pre_tool_call)
    ctx.register_hook("pre_gateway_dispatch", on_pre_gateway_dispatch)
    ctx.register_hook("on_session_end", on_session_end)
    ctx.register_command("tokenwatch", handle_slash_command, "Show or manage TokenWatch state", "[status|reset|unfreeze]")
    ctx.register_cli_command(
        "tokenwatch",
        "Show or manage TokenWatch token budget state",
        setup_cli_command,
        handle_cli_command,
        description="Monitor token usage and freezes",
    )


def on_session_start(*, session_id: str = "", model: str = "", platform: str = "", **_: Any) -> None:
    config = load_config()
    state = load_state()
    today = _today()
    if state.day != today:
        state.day = today
        state.daily = UsageCounters()
    if state.session_id != session_id:
        state.session_id = session_id
        state.session = UsageCounters()
        if config.get("scope", "session") == "session":
            state.frozen = False
            state.freeze_reason = ""
    state.last_model = model or state.last_model
    state.last_platform = platform or state.last_platform
    save_state(state)


def on_pre_api_request(
    *,
    session_id: str = "",
    model: str = "",
    provider: str = "",
    platform: str = "",
    approx_input_tokens: int = 0,
    api_call_count: int = 0,
    **_: Any,
) -> None:
    config = load_config()
    state = _prepare_state_for_request(session_id, model, provider, platform)
    if _is_frozen_for_scope(state, config):
        _notify_once(
            config,
            state,
            "pre_api_frozen",
            "freeze",
            f"TokenWatch is frozen: {state.freeze_reason or 'token budget reached'}. "
            "Hermes cannot cancel this LLM request from pre_api_request, but subsequent tools/gateway dispatch are blocked.",
        )
        return

    if not config.get("warn_on_predicted_limit", True):
        return

    predicted = _active_counters(state, config).input_tokens + _as_int(approx_input_tokens)
    limit = _as_int(config.get("limit_input_tokens", 0))
    if limit > 0 and predicted >= limit:
        msg = (
            f"Predicted input tokens for request #{api_call_count} would reach "
            f"{predicted:,}/{limit:,}."
        )
        _notify_once(config, state, "predicted_input_limit", "warning", msg)


def on_post_api_request(
    *,
    session_id: str = "",
    model: str = "",
    provider: str = "",
    platform: str = "",
    usage: Any = None,
    **_: Any,
) -> None:
    if not isinstance(usage, dict) or not usage:
        return
    config = load_config()
    state = _prepare_state_for_request(session_id, model, provider, platform)
    state.session.add(usage)
    state.daily.add(usage)
    state.all_time.add(usage)
    _evaluate_thresholds(config, state)
    save_state(state)


def on_pre_tool_call(*, tool_name: str = "", **_: Any) -> Optional[Dict[str, str]]:
    config = load_config()
    state = load_state()
    if _is_frozen_for_scope(state, config):
        message = state.freeze_reason or "TokenWatch token budget reached."
        return {
            "action": "block",
            "message": f"TokenWatch freeze active; blocked tool '{tool_name}'. {message}",
        }
    return None


def on_pre_gateway_dispatch(
    *,
    event: Any = None,
    gateway: Any = None,
    session_store: Any = None,
    **_: Any,
) -> Optional[Dict[str, str]]:
    global _LAST_GATEWAY, _LAST_GATEWAY_SOURCE
    if gateway is not None and event is not None:
        _LAST_GATEWAY = gateway
        _LAST_GATEWAY_SOURCE = getattr(event, "source", None)

    config = load_config()
    state = load_state()
    if not _is_frozen_for_scope(state, config):
        return None
    text = state.freeze_reason or "TokenWatch token budget reached."
    return {"action": "skip", "reason": text}


def on_session_end(**_: Any) -> None:
    state = load_state()
    save_state(state)


def handle_slash_command(raw_args: str = "") -> str:
    args = (raw_args or "").strip().split()
    command = args[0].lower() if args else "status"
    if command == "status":
        return format_status(load_config(), load_state())
    if command == "reset":
        reset_state()
        return "TokenWatch counters reset."
    if command == "unfreeze":
        state = load_state()
        state.frozen = False
        state.freeze_reason = ""
        save_state(state)
        return "TokenWatch freeze cleared."
    return "Usage: /tokenwatch [status|reset|unfreeze]"


def setup_cli_command(subparser: argparse.ArgumentParser) -> None:
    subcommands = subparser.add_subparsers(dest="tokenwatch_command")
    subcommands.add_parser("status", help="Show token usage and freeze state")
    subcommands.add_parser("reset", help="Reset all persisted counters")
    subcommands.add_parser("unfreeze", help="Clear a freeze without resetting counters")
    subparser.set_defaults(tokenwatch_command="status")


def handle_cli_command(args: argparse.Namespace) -> None:
    command = getattr(args, "tokenwatch_command", "status") or "status"
    if command == "status":
        print(format_status(load_config(), load_state()))
    elif command == "reset":
        reset_state()
        print("TokenWatch counters reset.")
    elif command == "unfreeze":
        state = load_state()
        state.frozen = False
        state.freeze_reason = ""
        save_state(state)
        print("TokenWatch freeze cleared.")
    else:
        print("Usage: hermes tokenwatch {status,reset,unfreeze}")


def load_config() -> Dict[str, Any]:
    config = dict(DEFAULT_CONFIG)
    config.update(_config_from_hermes())
    config.update(_config_from_file())
    _normalize_config(config)
    return config


def _config_from_hermes() -> Dict[str, Any]:
    try:
        from hermes_cli.config import load_config as hermes_load_config

        root = hermes_load_config()
    except Exception:
        return {}
    plugin_cfg = (((root or {}).get("plugins") or {}).get("entries") or {}).get(PLUGIN_ID, {})
    return plugin_cfg if isinstance(plugin_cfg, dict) else {}


def _config_from_file() -> Dict[str, Any]:
    path = os.environ.get(CONFIG_ENV, "")
    if not path:
        return {}
    data = _read_json_or_yaml(Path(path))
    return data if isinstance(data, dict) else {}


def _normalize_config(config: Dict[str, Any]) -> None:
    config["scope"] = str(config.get("scope") or "session").lower()
    if config["scope"] not in {"session", "daily", "all_time"}:
        config["scope"] = "session"
    for key in ("limit_total_tokens", "limit_input_tokens", "limit_output_tokens"):
        config[key] = max(0, _as_int(config.get(key, 0)))
    levels = config.get("warning_levels", [])
    if not isinstance(levels, list):
        levels = []
    normalized = []
    for level in levels:
        try:
            value = float(level)
        except (TypeError, ValueError):
            continue
        if value > 1:
            value = value / 100.0
        if 0 < value < 1:
            normalized.append(value)
    config["warning_levels"] = sorted(set(normalized))
    for key in (
        "freeze_on_limit",
        "warn_on_predicted_limit",
        "notify_console",
        "inject_cli_interrupt_on_freeze",
        "interrupt_gateway_on_freeze",
    ):
        config[key] = bool(config.get(key))
    config["notify_gateway"] = bool(config.get("notify_gateway", True))
    config["notification_channel"] = str(config.get("notification_channel") or "")
    config["notification_platform"] = str(config.get("notification_platform") or "")
    config["notify_webhook_url"] = str(config.get("notify_webhook_url") or "")


def load_state() -> TokenWatchState:
    path = state_path()
    if not path.exists():
        state = TokenWatchState(day=_today())
        return state
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            state = TokenWatchState.from_dict(data)
            if not state.day:
                state.day = _today()
            return state
    except Exception:
        pass
    return TokenWatchState(day=_today())


def save_state(state: TokenWatchState) -> None:
    path = state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(asdict(state), indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(path)


def reset_state() -> None:
    state = TokenWatchState(day=_today())
    save_state(state)
    _LAST_WARNED.clear()


def state_path() -> Path:
    override = os.environ.get(STATE_ENV)
    if override:
        return Path(override).expanduser()
    home = Path(os.environ.get("HERMES_HOME", Path.home() / ".hermes")).expanduser()
    return home / "tokenwatch" / "state.json"


def format_status(config: Dict[str, Any], state: TokenWatchState) -> str:
    active = _active_counters(state, config)
    lines = [
        "TokenWatch status",
        f"scope: {config.get('scope', 'session')}",
        f"frozen: {'yes' if _is_frozen_for_scope(state, config) else 'no'}",
    ]
    if state.freeze_reason:
        lines.append(f"reason: {state.freeze_reason}")
    lines.extend(
        [
            f"requests: {active.request_count:,}",
            f"input_tokens: {active.input_tokens:,}",
            f"output_tokens: {active.output_tokens:,}",
            f"total_tokens: {active.total_tokens:,}",
        ]
    )
    limits = _configured_limits(config)
    if limits:
        lines.append("limits: " + ", ".join(f"{name}={limit:,}" for name, limit in limits))
    else:
        lines.append("limits: none configured")
    return "\n".join(lines)


def _prepare_state_for_request(session_id: str, model: str, provider: str, platform: str) -> TokenWatchState:
    config = load_config()
    state = load_state()
    today = _today()
    if state.day != today:
        state.day = today
        state.daily = UsageCounters()
        if config.get("scope") == "daily":
            state.frozen = False
            state.freeze_reason = ""
    if session_id and state.session_id != session_id:
        state.session_id = session_id
        state.session = UsageCounters()
        if config.get("scope") == "session":
            state.frozen = False
            state.freeze_reason = ""
    state.last_model = model or state.last_model
    state.last_provider = provider or state.last_provider
    state.last_platform = platform or state.last_platform
    save_state(state)
    return state


def _evaluate_thresholds(config: Dict[str, Any], state: TokenWatchState) -> None:
    counters = _active_counters(state, config)
    for metric, used, limit in _metric_limits(config, counters):
        for level in config.get("warning_levels", []):
            threshold = int(limit * level)
            if threshold > 0 and used >= threshold:
                key = f"{metric}:{level}"
                _notify_once(
                    config,
                    state,
                    key,
                    "warning",
                    f"TokenWatch {metric} usage is {used:,}/{limit:,} ({used / limit:.0%}).",
                )
        if used >= limit:
            reason = f"{metric} token limit reached: {used:,}/{limit:,}."
            _notify_once(config, state, f"{metric}:limit", "limit", reason)
            if config.get("freeze_on_limit", False):
                _freeze(config, state, reason)


def _freeze(config: Dict[str, Any], state: TokenWatchState, reason: str) -> None:
    already_frozen = state.frozen and state.freeze_reason == reason
    state.frozen = True
    state.freeze_reason = reason
    if not already_frozen:
        _notify_once(config, state, f"freeze:{reason}", "freeze", f"TokenWatch freeze enabled. {reason}")
    if not already_frozen and config.get("inject_cli_interrupt_on_freeze", True) and _CTX is not None:
        try:
            _CTX.inject_message(f"[TokenWatch] Freeze active. {reason}", role="system")
        except Exception:
            pass
    if not already_frozen and config.get("interrupt_gateway_on_freeze", True):
        _interrupt_gateway_session(reason)


def _is_frozen_for_scope(state: TokenWatchState, config: Dict[str, Any]) -> bool:
    return bool(config.get("freeze_on_limit", False) and state.frozen)


def _active_counters(state: TokenWatchState, config: Dict[str, Any]) -> UsageCounters:
    scope = config.get("scope", "session")
    if scope == "daily":
        return state.daily
    if scope == "all_time":
        return state.all_time
    return state.session


def _metric_limits(config: Dict[str, Any], counters: UsageCounters) -> Iterable[Tuple[str, int, int]]:
    mapping = (
        ("input", counters.input_tokens, _as_int(config.get("limit_input_tokens", 0))),
        ("output", counters.output_tokens, _as_int(config.get("limit_output_tokens", 0))),
        ("total", counters.total_tokens, _as_int(config.get("limit_total_tokens", 0))),
    )
    for metric, used, limit in mapping:
        if limit > 0:
            yield metric, used, limit


def _configured_limits(config: Dict[str, Any]) -> List[Tuple[str, int]]:
    return [
        (name, limit)
        for name, limit in (
            ("input", _as_int(config.get("limit_input_tokens", 0))),
            ("output", _as_int(config.get("limit_output_tokens", 0))),
            ("total", _as_int(config.get("limit_total_tokens", 0))),
        )
        if limit > 0
    ]


def _notify_once(config: Dict[str, Any], state: TokenWatchState, key: str, level: str, message: str) -> None:
    scope_key = f"{config.get('scope', 'session')}:{state.session_id}:{state.day}"
    warned = _LAST_WARNED.setdefault(scope_key, set())
    if key in warned:
        return
    warned.add(key)
    _notify(config, level, message, state)


def _notify(config: Dict[str, Any], level: str, message: str, state: TokenWatchState) -> None:
    payload = {
        "plugin": PLUGIN_ID,
        "level": level,
        "message": message,
        "scope": config.get("scope", "session"),
        "session_id": state.session_id,
        "model": state.last_model,
        "provider": state.last_provider,
        "platform": state.last_platform,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    if config.get("notify_console", True):
        print(f"[tokenwatch:{level}] {message}", file=sys.stderr)
    if config.get("notify_gateway", True):
        _notify_gateway(config, payload)
    webhook = str(config.get("notify_webhook_url") or "")
    if webhook:
        _post_webhook(webhook, payload)


def _notify_gateway(config: Dict[str, Any], payload: Dict[str, Any]) -> None:
    gateway = _LAST_GATEWAY
    if gateway is None:
        return
    loop = getattr(gateway, "_gateway_loop", None)
    coro = _deliver_gateway_notification(gateway, config, payload)
    if loop is not None and getattr(loop, "is_running", lambda: False)():
        try:
            asyncio.run_coroutine_threadsafe(coro, loop)
            return
        except Exception:
            pass
    try:
        running_loop = asyncio.get_running_loop()
        running_loop.create_task(coro)
    except RuntimeError:
        try:
            asyncio.run(coro)
        except Exception:
            pass
    except Exception:
        pass


def _interrupt_gateway_session(reason: str) -> None:
    gateway = _LAST_GATEWAY
    source = _LAST_GATEWAY_SOURCE
    if gateway is None or source is None:
        return
    loop = getattr(gateway, "_gateway_loop", None)
    coro = _interrupt_gateway_session_async(gateway, source, reason)
    if loop is not None and getattr(loop, "is_running", lambda: False)():
        try:
            asyncio.run_coroutine_threadsafe(coro, loop)
            return
        except Exception:
            pass
    try:
        running_loop = asyncio.get_running_loop()
        running_loop.create_task(coro)
    except RuntimeError:
        try:
            asyncio.run(coro)
        except Exception:
            pass
    except Exception:
        pass


async def _interrupt_gateway_session_async(gateway: Any, source: Any, reason: str) -> None:
    session_key = ""
    try:
        session_entry = gateway.session_store.get_or_create_session(source)
        session_key = getattr(session_entry, "session_key", "") or ""
    except Exception:
        session_key = ""
    if not session_key:
        return
    interrupt_reason = f"TokenWatch freeze active. {reason}"
    try:
        stopper = getattr(gateway, "_interrupt_and_clear_session", None)
        if stopper is not None:
            await stopper(
                session_key,
                source,
                interrupt_reason=interrupt_reason,
                invalidation_reason="tokenwatch_freeze",
            )
            return
    except Exception:
        pass
    try:
        running_agent = getattr(gateway, "_running_agents", {}).get(session_key)
        if running_agent is not None and hasattr(running_agent, "interrupt"):
            running_agent.interrupt(interrupt_reason)
    except Exception:
        pass


async def _deliver_gateway_notification(gateway: Any, config: Dict[str, Any], payload: Dict[str, Any]) -> None:
    target = _resolve_gateway_target(gateway, config)
    if target is None:
        return
    adapter, chat_id = target
    content = payload.get("message") or "TokenWatch notification"
    try:
        await adapter.send(chat_id, content)
    except Exception:
        pass


def _resolve_gateway_target(gateway: Any, config: Dict[str, Any]) -> Optional[Tuple[Any, str]]:
    adapters = getattr(gateway, "adapters", None)
    if not isinstance(adapters, dict) or not adapters:
        return None

    platform_name = str(config.get("notification_platform") or "").strip()
    source = _LAST_GATEWAY_SOURCE
    if not platform_name and source is not None:
        platform = getattr(source, "platform", None)
        platform_name = getattr(platform, "value", str(platform or "")).strip()

    adapter = None
    for key, candidate in adapters.items():
        key_name = getattr(key, "value", str(key))
        if platform_name and key_name == platform_name:
            adapter = candidate
            break
    if adapter is None and len(adapters) == 1:
        adapter = next(iter(adapters.values()))
    if adapter is None:
        return None

    chat_id = str(config.get("notification_channel") or "").strip()
    if not chat_id and source is not None:
        chat_id = str(getattr(source, "chat_id", "") or "").strip()
    if not chat_id:
        home_channel = getattr(getattr(adapter, "config", None), "home_channel", None)
        chat_id = str(getattr(home_channel, "chat_id", "") or "").strip()
    if not chat_id:
        return None
    return adapter, chat_id


def _post_webhook(url: str, payload: Dict[str, Any]) -> None:
    try:
        data = json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
        urllib.request.urlopen(request, timeout=3).close()
    except Exception:
        pass


def _read_json_or_yaml(path: Path) -> Any:
    try:
        text = path.expanduser().read_text(encoding="utf-8")
    except Exception:
        return {}
    try:
        return json.loads(text)
    except Exception:
        pass
    try:
        import yaml

        return yaml.safe_load(text) or {}
    except Exception:
        return {}


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _as_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0
