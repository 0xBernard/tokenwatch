import importlib.util
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def load_plugin(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_TOKENWATCH_STATE", str(tmp_path / "state.json"))
    monkeypatch.setenv("HERMES_TOKENWATCH_CONFIG", str(tmp_path / "config.json"))
    spec = importlib.util.spec_from_file_location("tokenwatch_under_test", ROOT / "__init__.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def write_config(tmp_path, text):
    (tmp_path / "config.json").write_text(text, encoding="utf-8")


def test_records_usage_and_freezes_on_limit(tmp_path, monkeypatch):
    mod = load_plugin(tmp_path, monkeypatch)
    write_config(
        tmp_path,
        '{"scope":"session","limit_total_tokens":100,"warning_levels":[0.5],"freeze_on_limit":true,"notify_console":false}',
    )

    mod.on_session_start(session_id="s1", model="m", platform="cli")
    mod.on_post_api_request(
        session_id="s1",
        model="m",
        provider="p",
        usage={"input_tokens": 60, "output_tokens": 45, "total_tokens": 105},
    )

    state = mod.load_state()
    assert state.session.total_tokens == 105
    assert state.frozen is True
    block = mod.on_pre_tool_call(tool_name="terminal")
    assert block["action"] == "block"
    assert "terminal" in block["message"]


def test_reset_and_unfreeze_commands(tmp_path, monkeypatch):
    mod = load_plugin(tmp_path, monkeypatch)
    write_config(tmp_path, '{"limit_total_tokens":1,"freeze_on_limit":true,"notify_console":false}')
    mod.on_post_api_request(session_id="s1", usage={"input_tokens": 1, "output_tokens": 1, "total_tokens": 2})
    assert mod.load_state().frozen is True

    assert "cleared" in mod.handle_slash_command("unfreeze")
    assert mod.load_state().frozen is False
    assert "reset" in mod.handle_slash_command("reset")
    assert mod.load_state().session.total_tokens == 0


def test_status_reports_active_scope(tmp_path, monkeypatch):
    mod = load_plugin(tmp_path, monkeypatch)
    write_config(tmp_path, '{"scope":"daily","limit_input_tokens":10,"notify_console":false}')
    mod.on_post_api_request(session_id="s1", usage={"input_tokens": 3, "output_tokens": 2, "total_tokens": 5})

    status = mod.handle_slash_command("status")
    assert "scope: daily" in status
    assert "input_tokens: 3" in status
    assert "limits: input=10" in status


def test_gateway_target_uses_active_channel_by_default(tmp_path, monkeypatch):
    mod = load_plugin(tmp_path, monkeypatch)

    class Platform:
        value = "slack"

    class Source:
        platform = Platform()
        chat_id = "C-active"

    class Event:
        source = Source()

    class Adapter:
        pass

    class Gateway:
        adapters = {"slack": Adapter()}

    mod.on_pre_gateway_dispatch(event=Event(), gateway=Gateway())
    adapter, chat_id = mod._resolve_gateway_target(Gateway(), {"notification_channel": "", "notification_platform": ""})

    assert isinstance(adapter, Adapter)
    assert chat_id == "C-active"


def test_gateway_target_can_override_channel_and_platform(tmp_path, monkeypatch):
    mod = load_plugin(tmp_path, monkeypatch)

    class SlackAdapter:
        pass

    class DiscordAdapter:
        pass

    class Gateway:
        adapters = {"slack": SlackAdapter(), "discord": DiscordAdapter()}

    adapter, chat_id = mod._resolve_gateway_target(
        Gateway(),
        {"notification_channel": "D-target", "notification_platform": "discord"},
    )

    assert isinstance(adapter, DiscordAdapter)
    assert chat_id == "D-target"


def test_frozen_pre_api_notification_is_one_shot(tmp_path, monkeypatch):
    mod = load_plugin(tmp_path, monkeypatch)
    write_config(
        tmp_path,
        '{"limit_total_tokens":1,"freeze_on_limit":true,"notify_console":false,"notify_gateway":false}',
    )
    calls = []
    monkeypatch.setattr(mod, "_notify", lambda config, level, message, state: calls.append((level, message)))

    mod.on_post_api_request(session_id="s1", usage={"input_tokens": 1, "output_tokens": 1, "total_tokens": 2})
    mod.on_pre_api_request(session_id="s1")
    mod.on_pre_api_request(session_id="s1")

    freeze_messages = [message for level, message in calls if level == "freeze"]
    assert len(freeze_messages) == 2
    assert "freeze enabled" in freeze_messages[0]
    assert "Hermes cannot cancel" in freeze_messages[1]


def test_gateway_stop_piggybacks_stop_path_on_freeze(tmp_path, monkeypatch):
    mod = load_plugin(tmp_path, monkeypatch)
    write_config(
        tmp_path,
        '{"limit_total_tokens":1,"freeze_on_limit":true,"notify_console":false,"notify_gateway":false,"interrupt_gateway_on_freeze":true}',
    )
    stopped = []

    class Platform:
        value = "slack"

    class Source:
        platform = Platform()
        chat_id = "C-active"

    class Event:
        source = Source()

    class SessionStore:
        def get_or_create_session(self, source):
            return type("SessionEntry", (), {"session_key": "session-1"})()

    class Gateway:
        session_store = SessionStore()
        adapters = {"slack": object()}
        _gateway_loop = None

        async def _interrupt_and_clear_session(self, session_key, source, **kwargs):
            stopped.append((session_key, source.chat_id, kwargs))

    mod.on_pre_gateway_dispatch(event=Event(), gateway=Gateway())
    mod.on_post_api_request(session_id="s1", usage={"input_tokens": 1, "output_tokens": 1, "total_tokens": 2})

    assert stopped
    assert stopped[0][0] == "session-1"
    assert stopped[0][1] == "C-active"
    assert stopped[0][2]["invalidation_reason"] == "tokenwatch_freeze"
