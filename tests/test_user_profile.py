from types import SimpleNamespace

import httpx
import pytest

from mi_health_link import user_profile as up


@pytest.mark.parametrize("field,metric,unit", [
    (3, "valid_stand", "count"), (4, "intensity", "min"), (77, "unknown", None),
])
def test_active_goals(field, metric, unit):
    data = {
        "id": "secret", "birth": "1990-02-03", "weight": 50, "height": 160,
        "initial_weight": {"weight": 55}, "record_max_hrm": {"hrm": 170, "source": "secret"},
        "daily_step_goal": 7000, "daily_sleep_goal": 470, "daily_stand_goal": 10,
        "regular_goal_list": [{"field": 2, "target": 350}, {"field": 1, "target": 8000},
                              {"field": field, "target": 20, "name": "secret"}],
    }
    result = up.parse_profile(data)
    assert "secret" not in str(result) and "birth" not in result["profile"]
    assert up.parse_profile(data, include_birth=True)["profile"]["birth"] == "1990-02-03"
    assert result["profile"]["initial_weight_kg"] == 55
    assert result["profile"]["weight_kg"] == 50
    assert result["profile"]["record_max_hrm_bpm"] == 170
    assert result["regular_goal_list"][1]["target"] == 8000
    assert result["daily_goals"]["daily_step_goal"] == 7000
    assert result["third_ring"] == dict(field=field, metric=metric, unit=unit, target=20)


def test_missing_goals():
    assert up.parse_profile({"height": 160})["third_ring"] is None
    assert up.parse_profile({"height": False}) == {"error": "profile_invalid_response"}


def test_fetch(monkeypatch):
    monkeypatch.setattr(up, "load_settings", lambda: SimpleNamespace(credentials_file="", region=""))
    monkeypatch.setattr(up, "load_credentials", lambda *args: None)
    calls = []

    class Client:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def encrypted_post(self, path, payload, *, sign_path):
            calls.append((path, payload, sign_path))
            if len(calls) > 1:
                raise httpx.ReadTimeout("secret")
            return SimpleNamespace(status_code=200, json_data={"result": {"height": 160}})

    monkeypatch.setattr(up, "XiaomiHealthClient", lambda *a, **kw: Client())
    assert up.fetch_user_profile()["profile"]["height_cm"] == 160
    assert calls == [(up.sleep_peer.USER_PROFILE_PATH, {}, up.sleep_peer.USER_PROFILE_SIGN_PATH)]
    assert up.fetch_user_profile() == {"error": "profile_request_timeout"}


def test_missing_first_ring_keeps_third_position():
    result = up.parse_profile({"regular_goal_list": [
        None, {"field": 1, "target": 7500}, {"field": 3, "target": 9},
    ]})
    assert result["third_ring"]["metric"] == "valid_stand"


def test_profile_mcp(monkeypatch):
    import asyncio
    from mcp import Client
    from mi_health_link.mcp_server import create_stdio_mcp_server

    def fetch(*, include_birth):
        return up.parse_profile({"birth": "1990-02-03", "height": 160}, include_birth=include_birth)

    monkeypatch.setattr(up, "fetch_user_profile", fetch)

    async def run():
        async with Client(create_stdio_mcp_server(), raise_exceptions=True) as client:
            tool = next(t for t in (await client.list_tools()).tools if t.name == "get_user_profile")
            assert tool.annotations.read_only_hint
            assert tool.annotations.open_world_hint
            result = await client.call_tool("get_user_profile", {})
            assert "birth" not in result.structured_content["profile"]
            result = await client.call_tool("get_user_profile", {"include_birth": True})
            assert result.structured_content["profile"]["birth"] == "1990-02-03"

    asyncio.run(run())
