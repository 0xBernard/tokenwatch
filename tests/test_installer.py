import importlib.util
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def load_installer():
    spec = importlib.util.spec_from_file_location("tokenwatch_installer_under_test", ROOT / "install.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_parse_warning_levels_accepts_percentages_and_fractions():
    installer = load_installer()

    assert installer.parse_warning_levels("50,0.8,95,bad") == [0.5, 0.8, 0.95]


def test_update_config_enables_plugin_and_preserves_existing(tmp_path):
    installer = load_installer()
    config = tmp_path / "config.yaml"
    config.write_text(
        "model: test-model\nplugins:\n  enabled:\n    - other\n  entries:\n    other:\n      ok: true\n",
        encoding="utf-8",
    )

    installer.update_hermes_config(
        config,
        {
            "scope": "daily",
            "limit_total_tokens": 123,
            "limit_input_tokens": 0,
            "limit_output_tokens": 0,
            "warning_levels": [0.5],
            "freeze_on_limit": True,
            "warn_on_predicted_limit": True,
            "notify_console": False,
            "notify_gateway": True,
            "notification_channel": "",
            "notification_platform": "",
            "notify_webhook_url": "https://example.test/hook",
            "inject_cli_interrupt_on_freeze": True,
            "interrupt_gateway_on_freeze": True,
        },
    )

    import yaml

    data = yaml.safe_load(config.read_text(encoding="utf-8"))
    assert data["model"] == "test-model"
    assert data["plugins"]["enabled"] == ["other", "tokenwatch"]
    assert data["plugins"]["entries"]["other"]["ok"] is True
    assert data["plugins"]["entries"]["tokenwatch"]["scope"] == "daily"
    assert data["plugins"]["entries"]["tokenwatch"]["limit_total_tokens"] == 123
    assert data["plugins"]["entries"]["tokenwatch"]["notify_gateway"] is True
    assert data["plugins"]["entries"]["tokenwatch"]["interrupt_gateway_on_freeze"] is True


def test_copy_plugin_writes_hermes_files(tmp_path):
    installer = load_installer()
    dest = tmp_path / "tokenwatch"

    installer.copy_plugin(dest)

    assert (dest / "plugin.yaml").exists()
    assert (dest / "__init__.py").exists()
    assert (dest / "README.md").exists()


def test_dry_run_accepts_scripted_setup(tmp_path, capsys):
    installer = load_installer()

    result = installer.main(
        [
            "--dry-run",
            "--hermes-home",
            str(tmp_path / ".hermes"),
            "--scope",
            "daily",
            "--limit-total-tokens",
            "5000",
            "--warning-levels",
            "50,90",
            "--freeze",
            "--notification-channel",
            "C123",
            "--notification-platform",
            "slack",
        ]
    )

    out = capsys.readouterr().out
    assert result == 0
    assert "TokenWatch install dry run" in out
    assert '"scope": "daily"' in out
    assert '"limit_total_tokens": 5000' in out
    assert '"notification_channel": "C123"' in out
