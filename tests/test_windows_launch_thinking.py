"""Launch settings only. No camera, model, JShi service or production data directory."""
from io import BytesIO
import json

import pytest

from jshi.app.model_settings import effort_options
from tools.model_desk import services


LOCAL = "mlx-community/Qwen4-35B-A3B-4bit"
REMOTE = "deepseek-v4-flash"
MLX = {"service": "mlx", "model": LOCAL}
DS = {"service": "deepseek", "model": REMOTE}


def test_launch_options_keep_current_model_and_show_effective_thinking(monkeypatch, tmp_path):
    monkeypatch.setenv("JSHI_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("JSHI_MLX_MODEL", LOCAL)
    monkeypatch.setenv("PYTHONPATH", str(services.JSHI / "src"))
    monkeypatch.setattr(services, "lan_addresses", lambda: {})
    saved = {
        "services": {"deepseek": {"api_key": "dummy_private_value"}},
        "global_profile": {"choices": [DS], "effort": "low"},
        "profiles": {
            "write_zone": {"choices": [MLX], "effort": "off", "mlx_effort": "native_low", "effort_explicit": True},
            "introspection": {"choices": [MLX], "effort": "off"},
            "cognition": {"choices": [MLX], "effort": "off", "effort_explicit": True},
        },
    }
    path = tmp_path / "model_settings.local.json"
    path.write_text(json.dumps(saved), encoding="utf-8")
    config = services.launch_options()
    assert "dummy_private_value" not in json.dumps(config)
    assert config["visionModels"]["mlx"] == config["models"]["mlx"] == [LOCAL]
    info = config["thinking"]
    assert info["introspection"]["current"] == "high"
    assert info["cognition"]["current"] == info["voice_jev"]["current"] == "off"
    assert info["write_zone"]["current"] == "native_low"
    for name, route in info.items():
        assert route["models"]["mlx|"+LOCAL]["default"] == ("high" if name == "introspection" else "off")
        assert set(route["models"]["mlx|"+LOCAL]["levels"]) == {"off", "minimal", "low", "native_low", "high", "xhigh"}
        assert set(route["models"]["deepseek|"+REMOTE]["levels"]) == {"off", "low", "high", "max"}
    assert json.loads(path.read_text()) == saved
    assert services.launch_efforts({}, config) == {}
    with pytest.raises(ValueError, match="思考等级"):
        services.launch_efforts({"effort_introspection": "mlx|"+LOCAL+"|max"}, config)
    with pytest.raises(ValueError, match="思考等级"):
        services.launch_efforts({"effort_cognition": "deepseek|"+REMOTE+"|low"}, config)


@pytest.fixture
def saved_changes(monkeypatch):
    def provider(item):
        service, model = item["service"], item["model"]
        return {"models": [model], "efforts": {model: effort_options(service, model)},
                "endpoint": "not-used", "has_key": service == "deepseek"}

    global_profile = {"choices": [DS], "effort": "low"}
    settings = {
        "services": {"deepseek": provider(DS), "mlx": provider(MLX)},
        "global_profile": global_profile,
        "rows": {"cognition": {"profile": global_profile}, "introspection": {"profile": global_profile},
                 "write_zone": {"profile": {"choices": [MLX, DS], "effort": "off"}}},
    }
    posts = []

    def open_mock(request, timeout):
        if isinstance(request, str):
            assert request.endswith("/model-settings")
            return BytesIO(json.dumps(settings).encode())
        assert request.full_url.endswith("/model-settings")
        posts.append(json.loads(request.data))
        return BytesIO(b"{}")

    monkeypatch.setattr(services.http, "open", open_mock)
    return posts


def test_effort_only_changes_keep_fallback_and_do_not_change_other_routes(saved_changes):
    with pytest.raises(ValueError, match="思考等级"):
        services.apply_models("", "", "", efforts={"write_zone": ("mlx|"+LOCAL, "xhigh")})
    assert saved_changes == []  # The DeepSeek fallback cannot use the local xhigh key.
    services.apply_models("", "", "", efforts={"write_zone": ("mlx|"+LOCAL, "high")})
    assert saved_changes == [{"name": "write_zone", "profile": {
        "choices": [MLX, DS], "scope": "write_zone", "effort_explicit": True, "effort": "high"}}]


def test_launch_changes_model_and_effort_together(saved_changes):
    services.apply_models("", "", "", {"introspection": "mlx|"+LOCAL},
                          {"introspection": ("mlx|"+LOCAL, "xhigh"),
                           "cognition": ("deepseek|"+REMOTE, "max")})
    actual = {item["name"]: item["profile"] for item in saved_changes}
    assert actual == {
        "introspection": {"scope": "introspection", "choices": [MLX], "effort": "xhigh", "effort_explicit": True},
        "cognition": {"scope": "cognition", "choices": [DS], "effort": "max", "effort_explicit": True},
    }


def test_change_model_only_enables_thinking_for_introspection(saved_changes):
    services.apply_models("", "", "", {"introspection": "mlx|"+LOCAL, "cognition": "mlx|"+LOCAL})
    assert {item["name"]: item["profile"]["effort"] for item in saved_changes} == {
        "introspection": "high", "cognition": "off"}


def test_effort_only_follows_new_global_model_and_is_saved_first(saved_changes):
    services.apply_models("mlx|"+LOCAL, "", "", efforts={"introspection": ("mlx|"+LOCAL, "native_low")})
    assert [row["name"] for row in saved_changes] == ["introspection", "all"]
    assert saved_changes[0]["profile"]["choices"] == [MLX]
    assert saved_changes[0]["profile"]["effort"] == "native_low"
