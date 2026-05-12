"""Install and configure the TokenWatch Hermes plugin."""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import sysconfig
from pathlib import Path
from typing import Any, Dict, Iterable

PLUGIN_ID = "tokenwatch"
PLUGIN_FILES = ("plugin.yaml", "__init__.py", "README.md")

DEFAULT_PLUGIN_CONFIG: Dict[str, Any] = {
    "scope": "session",
    "limit_total_tokens": 100000,
    "limit_input_tokens": 0,
    "limit_output_tokens": 0,
    "warning_levels": [0.5, 0.8, 0.95],
    "freeze_on_limit": True,
    "warn_on_predicted_limit": True,
    "notify_console": True,
    "notify_gateway": True,
    "notification_channel": "",
    "notification_platform": "",
    "notify_webhook_url": "",
    "inject_cli_interrupt_on_freeze": True,
    "interrupt_gateway_on_freeze": True,
}


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    hermes_home = Path(args.hermes_home).expanduser()
    config_path = Path(args.config).expanduser() if args.config else hermes_home / "config.yaml"
    plugin_dir = Path(args.plugin_dir).expanduser() if args.plugin_dir else hermes_home / "plugins" / PLUGIN_ID

    plugin_config = build_plugin_config(args)
    if args.interactive:
        plugin_config = prompt_for_config(plugin_config)

    if args.dry_run:
        print("TokenWatch install dry run")
        print(f"plugin_dir: {plugin_dir}")
        print(f"config_path: {config_path}")
        print(json.dumps(plugin_config, indent=2))
        return 0

    copy_plugin(plugin_dir)
    update_hermes_config(config_path, plugin_config)

    print(f"TokenWatch installed to {plugin_dir}")
    print(f"Updated Hermes config at {config_path}")
    print("Run `hermes plugins list` to verify, or `hermes tokenwatch status` after startup.")
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Install and configure the TokenWatch Hermes plugin.")
    parser.add_argument("--hermes-home", default=str(Path.home() / ".hermes"), help="Hermes home directory")
    parser.add_argument("--config", default="", help="Path to Hermes config.yaml")
    parser.add_argument("--plugin-dir", default="", help="Destination plugin directory")
    parser.add_argument("--scope", choices=("session", "daily", "all_time"), default=None)
    parser.add_argument("--limit-total-tokens", type=int, default=None)
    parser.add_argument("--limit-input-tokens", type=int, default=None)
    parser.add_argument("--limit-output-tokens", type=int, default=None)
    parser.add_argument("--warning-levels", default=None, help="Comma-separated percentages or fractions, e.g. 50,80,95")
    parser.add_argument("--webhook-url", default=None)
    parser.add_argument("--notification-channel", default=None, help="Gateway chat/channel ID. Blank uses the active/default channel.")
    parser.add_argument("--notification-platform", default=None, help="Gateway platform name when a specific channel is configured.")
    parser.add_argument("--no-console", action="store_true", help="Disable stderr notifications")
    parser.add_argument("--no-gateway", action="store_true", help="Disable Hermes gateway/channel notifications")
    parser.add_argument("--freeze", dest="freeze_on_limit", action="store_true", default=None)
    parser.add_argument("--no-freeze", dest="freeze_on_limit", action="store_false")
    parser.add_argument("--no-predicted-warning", action="store_true")
    parser.add_argument("--no-cli-interrupt", action="store_true")
    parser.add_argument("--no-gateway-interrupt", action="store_true")
    parser.add_argument("--interactive", action="store_true", help="Prompt for setup values")
    parser.add_argument("--dry-run", action="store_true")
    return parser.parse_args(argv)


def build_plugin_config(args: argparse.Namespace) -> Dict[str, Any]:
    config = dict(DEFAULT_PLUGIN_CONFIG)
    for arg_name, config_name in (
        ("scope", "scope"),
        ("limit_total_tokens", "limit_total_tokens"),
        ("limit_input_tokens", "limit_input_tokens"),
        ("limit_output_tokens", "limit_output_tokens"),
        ("webhook_url", "notify_webhook_url"),
        ("notification_channel", "notification_channel"),
        ("notification_platform", "notification_platform"),
        ("freeze_on_limit", "freeze_on_limit"),
    ):
        value = getattr(args, arg_name)
        if value is not None:
            config[config_name] = value
    if args.warning_levels is not None:
        config["warning_levels"] = parse_warning_levels(args.warning_levels)
    if args.no_console:
        config["notify_console"] = False
    if args.no_gateway:
        config["notify_gateway"] = False
    if args.no_predicted_warning:
        config["warn_on_predicted_limit"] = False
    if args.no_cli_interrupt:
        config["inject_cli_interrupt_on_freeze"] = False
    if args.no_gateway_interrupt:
        config["interrupt_gateway_on_freeze"] = False
    return normalize_plugin_config(config)


def prompt_for_config(config: Dict[str, Any]) -> Dict[str, Any]:
    print("Configure TokenWatch. Press Enter to keep the shown default.")
    config["scope"] = prompt_choice("Budget scope", ("session", "daily", "all_time"), config["scope"])
    config["limit_total_tokens"] = prompt_int("Total token limit, 0 disables", config["limit_total_tokens"])
    config["limit_input_tokens"] = prompt_int("Input token limit, 0 disables", config["limit_input_tokens"])
    config["limit_output_tokens"] = prompt_int("Output token limit, 0 disables", config["limit_output_tokens"])
    config["warning_levels"] = parse_warning_levels(
        prompt_text("Warning levels as percentages/fractions", format_warning_levels(config["warning_levels"]))
    )
    config["notify_console"] = prompt_bool("Print warnings to Hermes stderr", config["notify_console"])
    config["notify_gateway"] = prompt_bool("Send warnings to the Hermes gateway/channel", config["notify_gateway"])
    config["notification_channel"] = prompt_text("Gateway channel ID, blank uses the active/default channel", config["notification_channel"])
    config["notification_platform"] = prompt_text("Gateway platform for that channel, blank auto-detects", config["notification_platform"])
    config["notify_webhook_url"] = prompt_text("External webhook URL, blank disables", config["notify_webhook_url"])
    config["freeze_on_limit"] = prompt_bool("Freeze operations when a limit is reached", config["freeze_on_limit"])
    config["warn_on_predicted_limit"] = prompt_bool("Warn before requests predicted to cross input limit", config["warn_on_predicted_limit"])
    config["inject_cli_interrupt_on_freeze"] = prompt_bool("Inject a CLI interrupt message on freeze", config["inject_cli_interrupt_on_freeze"])
    config["interrupt_gateway_on_freeze"] = prompt_bool("Stop the active Hermes gateway run on freeze", config["interrupt_gateway_on_freeze"])
    return normalize_plugin_config(config)


def copy_plugin(destination: Path) -> None:
    source = find_plugin_source()
    destination.mkdir(parents=True, exist_ok=True)
    for name in PLUGIN_FILES:
        shutil.copy2(source / name, destination / name)


def find_plugin_source() -> Path:
    local_source = Path(__file__).resolve().parent
    if all((local_source / name).exists() for name in PLUGIN_FILES):
        return local_source

    candidates = []
    data_root = sysconfig.get_path("data")
    if data_root:
        candidates.append(Path(data_root) / "share" / "hermes-tokenwatch")
    candidates.extend(Path(part) / "share" / "hermes-tokenwatch" for part in sys.path if part)
    for candidate in candidates:
        if all((candidate / name).exists() for name in PLUGIN_FILES):
            return candidate

    raise SystemExit("Could not locate TokenWatch plugin files in this installation.")


def update_hermes_config(config_path: Path, plugin_config: Dict[str, Any]) -> None:
    yaml = require_yaml()
    config_path.parent.mkdir(parents=True, exist_ok=True)
    if config_path.exists():
        raw = config_path.read_text(encoding="utf-8")
        data = yaml.safe_load(raw) or {}
        if not isinstance(data, dict):
            raise SystemExit(f"Refusing to update non-mapping config: {config_path}")
    else:
        data = {}

    plugins = data.setdefault("plugins", {})
    if not isinstance(plugins, dict):
        raise SystemExit("Refusing to overwrite non-mapping `plugins` config.")
    enabled = plugins.setdefault("enabled", [])
    if not isinstance(enabled, list):
        raise SystemExit("Refusing to overwrite non-list `plugins.enabled` config.")
    if PLUGIN_ID not in enabled:
        enabled.append(PLUGIN_ID)
    entries = plugins.setdefault("entries", {})
    if not isinstance(entries, dict):
        raise SystemExit("Refusing to overwrite non-mapping `plugins.entries` config.")
    existing = entries.get(PLUGIN_ID, {})
    if not isinstance(existing, dict):
        existing = {}
    existing.update(plugin_config)
    entries[PLUGIN_ID] = existing

    config_path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")


def require_yaml() -> Any:
    try:
        import yaml

        return yaml
    except Exception as exc:
        raise SystemExit("PyYAML is required to update Hermes config.yaml. Install with `python -m pip install PyYAML`.") from exc


def normalize_plugin_config(config: Dict[str, Any]) -> Dict[str, Any]:
    normalized = dict(config)
    normalized["scope"] = normalized.get("scope") if normalized.get("scope") in {"session", "daily", "all_time"} else "session"
    for key in ("limit_total_tokens", "limit_input_tokens", "limit_output_tokens"):
        normalized[key] = max(0, int(normalized.get(key) or 0))
    normalized["warning_levels"] = parse_warning_levels(normalized.get("warning_levels", []))
    for key in (
        "freeze_on_limit",
        "warn_on_predicted_limit",
        "notify_console",
        "inject_cli_interrupt_on_freeze",
        "interrupt_gateway_on_freeze",
    ):
        normalized[key] = bool(normalized.get(key))
    normalized["notify_gateway"] = bool(normalized.get("notify_gateway", True))
    normalized["notification_channel"] = str(normalized.get("notification_channel") or "")
    normalized["notification_platform"] = str(normalized.get("notification_platform") or "")
    normalized["notify_webhook_url"] = str(normalized.get("notify_webhook_url") or "")
    return normalized


def parse_warning_levels(value: str | Iterable[Any]) -> list[float]:
    if isinstance(value, str):
        parts = [part.strip() for part in value.split(",")]
    else:
        parts = list(value)
    levels = []
    for part in parts:
        if part == "":
            continue
        try:
            level = float(part)
        except (TypeError, ValueError):
            continue
        if level > 1:
            level /= 100.0
        if 0 < level < 1:
            levels.append(level)
    return sorted(set(levels))


def format_warning_levels(levels: Iterable[float]) -> str:
    return ",".join(str(int(level * 100)) for level in levels)


def prompt_text(label: str, default: str) -> str:
    value = input(f"{label} [{default}]: ").strip()
    return value if value else default


def prompt_int(label: str, default: int) -> int:
    while True:
        value = prompt_text(label, str(default))
        try:
            return max(0, int(value))
        except ValueError:
            print("Enter a non-negative integer.")


def prompt_bool(label: str, default: bool) -> bool:
    suffix = "Y/n" if default else "y/N"
    while True:
        value = input(f"{label} [{suffix}]: ").strip().lower()
        if not value:
            return default
        if value in {"y", "yes", "true", "1"}:
            return True
        if value in {"n", "no", "false", "0"}:
            return False
        print("Enter yes or no.")


def prompt_choice(label: str, choices: tuple[str, ...], default: str) -> str:
    while True:
        value = prompt_text(f"{label} ({'/'.join(choices)})", default)
        if value in choices:
            return value
        print(f"Choose one of: {', '.join(choices)}")


if __name__ == "__main__":
    raise SystemExit(main())
