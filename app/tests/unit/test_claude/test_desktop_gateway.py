"""Tests for src.claude.desktop_gateway and src.claude.model_override."""

import os
from types import SimpleNamespace

import pytest

from src.claude import desktop_gateway as dg
from src.claude import model_override as mo


@pytest.fixture(autouse=True)
def _reset_caches():
    dg._scan_cache.update(stamp=0.0, result=None)
    dg._MODEL_CACHE.update(stamp=0.0, cache_key="", models=[])
    yield
    dg._scan_cache.update(stamp=0.0, result=None)
    dg._MODEL_CACHE.update(stamp=0.0, cache_key="", models=[])


def test_mask_key_never_reveals_the_key():
    key = "sk-test-SUPERSECRET-0123456789"
    masked = dg.mask_key(key)
    assert masked.startswith("sk-tes")
    assert "SUPERSECRET" not in masked
    assert masked.endswith(f"({len(key)})")
    assert dg.mask_key("") == "<empty>"


def test_is_desktop_cli_path():
    good = (
        r"C:\Users\alice\AppData\Local\Claude-3p\claude-code\2.1.353"
        r"\f5626b3f7bde\claude.exe"
    )
    assert dg._is_desktop_cli_path(good) is True
    assert dg._is_desktop_cli_path(
        r"D:\Apps\Claude-3p\claude-code\2.1.353\abc\claude.exe"
    )
    # SDK-bundled CLI inside the bot venv must not be mistaken for desktop
    assert (
        dg._is_desktop_cli_path(
            r"D:\proj\app\.venv\Lib\site-packages\claude_agent_sdk"
            r"\_bundled\claude.exe"
        )
        is False
    )
    assert dg._is_desktop_cli_path(r"C:\Windows\System32\cmd.exe") is False


def test_refresh_uses_desktop_credentials_when_present(monkeypatch):
    monkeypatch.setattr(
        dg,
        "find_desktop_gateway_env",
        lambda force=False: {
            "ANTHROPIC_API_KEY": "sk-desktop-key-xxxx",
            "ANTHROPIC_BASE_URL": "https://gw.example",
        },
    )
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    info = dg.refresh_from_desktop(
        {
            "ANTHROPIC_API_KEY": "sk-env-key-yyyy",
            "ANTHROPIC_BASE_URL": "https://env.example",
            "ANTHROPIC_AUTH_TOKEN": None,
        }
    )
    assert info["source"] == "desktop"
    assert info["base_url"] == "https://gw.example"
    assert os.environ["ANTHROPIC_API_KEY"] == "sk-desktop-key-xxxx"
    assert os.environ["ANTHROPIC_BASE_URL"] == "https://gw.example"
    assert "desktop-key" not in info["key"]  # only a masked fingerprint


def test_refresh_falls_back_to_env_when_no_desktop(monkeypatch):
    monkeypatch.setattr(dg, "find_desktop_gateway_env", lambda force=False: None)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-desktop-key-xxxx")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://gw.example")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "leftover-token")
    info = dg.refresh_from_desktop(
        {
            "ANTHROPIC_API_KEY": "sk-env-key-yyyy",
            "ANTHROPIC_BASE_URL": "https://env.example",
            "ANTHROPIC_AUTH_TOKEN": None,
        }
    )
    assert info["source"] == "env"
    assert info["base_url"] == "https://env.example"
    assert os.environ["ANTHROPIC_API_KEY"] == "sk-env-key-yyyy"
    assert os.environ["ANTHROPIC_BASE_URL"] == "https://env.example"
    # desktop-only variable is removed again
    assert "ANTHROPIC_AUTH_TOKEN" not in os.environ


def test_find_desktop_gateway_env_is_cached(monkeypatch):
    calls = []
    monkeypatch.setattr(
        dg, "_scan_desktop_gateway_env", lambda: calls.append(1) or {"ANTHROPIC_API_KEY": "k"}
    )
    first = dg.find_desktop_gateway_env()
    second = dg.find_desktop_gateway_env()
    assert first == second == {"ANTHROPIC_API_KEY": "k"}
    assert len(calls) == 1
    dg.find_desktop_gateway_env(force=True)
    assert len(calls) == 2


def test_claude_models_filters_to_anthropic():
    models = [
        {"id": "claude-opus-5-5", "owned_by": "anthropic", "billing": ""},
        {"id": "gpt-6.2-astra", "owned_by": "openai", "billing": ""},
        {"id": "claude-custom", "owned_by": "acme-gateway", "billing": ""},
        {"id": "gemini-4-argon", "owned_by": "google", "billing": ""},
    ]
    ids = [m["id"] for m in dg.claude_models(models)]
    assert ids == ["claude-opus-5-5", "claude-custom"]


def test_list_gateway_models_parses_and_caches(monkeypatch):
    calls = []

    class _Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {
                "object": "list",
                "data": [
                    {"id": "claude-opus-5-5", "owned_by": "anthropic"},
                    {"id": "claude-opus-4.7", "owned_by": "anthropic", "billing": "purchased_credits"},
                ],
            }

    import httpx

    def fake_get(url, headers=None, timeout=None):
        calls.append((url, dict(headers or {})))
        return _Resp()

    monkeypatch.setattr(httpx, "get", fake_get)
    models = dg.list_gateway_models("https://gw.example/", "sk-test-key", force=True)
    assert [m["id"] for m in models] == ["claude-opus-5-5", "claude-opus-4.7"]
    assert models[1]["billing"] == "purchased_credits"
    assert calls[0][0] == "https://gw.example/v1/models"
    assert calls[0][1]["x-api-key"] == "sk-test-key"
    # second call served from cache
    again = dg.list_gateway_models("https://gw.example/", "sk-test-key")
    assert again == models
    assert len(calls) == 1


def test_list_gateway_models_without_base_url(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    with pytest.raises(RuntimeError):
        dg.list_gateway_models()


def test_model_override_roundtrip(tmp_path):
    settings = SimpleNamespace(database_path=tmp_path / "data" / "bot.db")
    assert mo.load_model_override(settings) is None
    mo.save_model_override(settings, "claude-opus-5-5")
    assert (tmp_path / "data" / "model_override.json").exists()
    assert mo.load_model_override(settings) == "claude-opus-5-5"
    mo.save_model_override(settings, "claude-sonnet-5-5")
    assert mo.load_model_override(settings) == "claude-sonnet-5-5"
    mo.save_model_override(settings, None)
    assert not (tmp_path / "data" / "model_override.json").exists()
    assert mo.load_model_override(settings) is None


def test_model_override_ignores_corrupt_file(tmp_path):
    path = tmp_path / "model_override.json"
    path.write_text("{not json", encoding="utf-8")
    settings = SimpleNamespace(database_path=tmp_path / "bot.db")
    assert mo.load_model_override(settings) is None


def test_sdk_manager_loads_saved_model_override(tmp_path):
    from src.claude.sdk_integration import ClaudeSDKManager
    from src.config import create_test_config

    data = tmp_path / "data"
    data.mkdir()
    (data / "model_override.json").write_text(
        '{"model": "claude-opus-5-5"}', encoding="utf-8"
    )
    cfg = create_test_config(
        approved_directory=str(tmp_path),
        database_url=f"sqlite:///{data / 'bot.db'}",
        anthropic_api_key=None,
    )
    ClaudeSDKManager(cfg)
    assert cfg.claude_model == "claude-opus-5-5"


def test_sdk_manager_refresh_uses_env_values_as_base(tmp_path, monkeypatch):
    from src.claude import sdk_integration
    from src.config import create_test_config

    monkeypatch.setenv("ANTHROPIC_API_KEY", "placeholder")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://env.example")
    cfg = create_test_config(
        approved_directory=str(tmp_path),
        database_url="sqlite:///:memory:",
        anthropic_api_key="sk-env-000000000000",
    )
    seen = {}

    def fake_refresh(base):
        seen.update(base)
        return {
            "source": "env",
            "base_url": base.get("ANTHROPIC_BASE_URL") or "",
            "key": dg.mask_key(base.get("ANTHROPIC_API_KEY") or ""),
        }

    monkeypatch.setattr(sdk_integration, "refresh_from_desktop", fake_refresh)
    mgr = sdk_integration.ClaudeSDKManager(cfg)
    info = mgr.refresh_gateway_env()
    assert seen["ANTHROPIC_API_KEY"] == "sk-env-000000000000"
    assert seen["ANTHROPIC_BASE_URL"] == "https://env.example"
    assert seen["ANTHROPIC_AUTH_TOKEN"] is None
    assert info["source"] == "env"
