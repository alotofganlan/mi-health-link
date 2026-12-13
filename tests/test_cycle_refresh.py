from __future__ import annotations

import argparse
from datetime import date, datetime
import json
from pathlib import Path
import stat
from zoneinfo import ZoneInfo

import pytest

import mi_health_link.auto_sync as auto_sync
from mi_health_link.algo_curse import load_algo_curse_file
from mi_health_link.cycle_prediction import local_midnight_epoch, predict_xiaomi_cycle
import mi_health_link.cycle_refresh as cycle_refresh


SHANGHAI = ZoneInfo("Asia/Shanghai")


def _sec(day_iso: str) -> int:
    return local_midnight_epoch(date.fromisoformat(day_iso), SHANGHAI)


def _boundary(kind: str, day: str) -> dict[str, str]:
    return {"record_type": kind, "start_at": f"{day}T00:00:00+08:00"}


def _four_cycles() -> list[dict[str, str]]:
    return [
        _boundary("period_start", "2026-06-08"),
        _boundary("period_end", "2026-06-13"),
        _boundary("period_start", "2026-07-04"),
        _boundary("period_end", "2026-07-08"),
        _boundary("period_start", "2026-08-01"),
        _boundary("period_end", "2026-08-05"),
        _boundary("period_start", "2026-09-01"),
        _boundary("period_end", "2026-09-05"),
    ]


def _replay_rows(*, status: int = 0) -> list[dict[str, int]]:
    return [
        {
            "id": 0,
            "startTime": _sec("2026-09-01"),
            "endTime": _sec("2026-09-05"),
            "ovulationTime": _sec("2026-09-14"),
            "cursePeriod": 5,
            "menstrualPeriod": 28,
            "status": status,
        },
        {
            "id": 1,
            "startTime": _sec("2026-09-29"),
            "endTime": _sec("2026-10-03"),
            "ovulationTime": _sec("2026-10-13"),
            "cursePeriod": 5,
            "menstrualPeriod": 28,
            "status": status,
        },
        {
            "id": 2,
            "startTime": _sec("2026-10-27"),
            "endTime": _sec("2026-10-31"),
            "ovulationTime": _sec("2026-11-10"),
            "cursePeriod": 5,
            "menstrualPeriod": 28,
            "status": status,
        },
    ]


class FakeReader:
    def __init__(
        self,
        *,
        menstrual: list[dict[str, str]] | None = None,
        latest_temp_at: str | None = "2026-09-15T07:00:00+08:00",
        temp_count: int = 30,
    ) -> None:
        self.menstrual = _four_cycles() if menstrual is None else menstrual
        self.latest_temp_at = latest_temp_at
        self.temp_count = temp_count

    def query_all(self, metric: str, *, start_at: str, end_at: str):
        if metric == "menstruation":
            return {"metric": metric, "count": len(self.menstrual), "records": list(self.menstrual)}
        return {"metric": metric, "count": 0, "records": []}

    def coverage(self, metric: str, *, start_at: str, end_at: str):
        if metric == "temperature_characteristic":
            return {
                "metric": metric,
                "count": self.temp_count,
                "first_at": "2026-08-01T07:00:00+08:00" if self.temp_count else None,
                "latest_at": self.latest_temp_at,
            }
        return {"metric": metric, "count": 0, "first_at": None, "latest_at": None}


def test_refresh_cycle_cache_calls_replay_with_exact_unix_seconds_and_writes_atomically(
    tmp_path: Path,
) -> None:
    cache_path = tmp_path / "algo_curse_cache.json"
    as_of_epoch = int(datetime(2026, 9, 15, 9, 30, 0, tzinfo=SHANGHAI).timestamp())
    fetch_calls: list[dict[str, object]] = []
    replay_calls: list[dict[str, object]] = []

    def fake_fetch(client, *, as_of: int, tz_seconds: int = 28800) -> list[bytes]:
        fetch_calls.append({"client": client, "as_of": as_of, "tz_seconds": tz_seconds})
        return [b"feat-1", b"feat-2"]

    def fake_replay(
        *,
        features: list[bytes],
        starts: list[int],
        ends: list[int],
        cycle_days: int,
        period_days: int,
        next_start: int,
        next_end: int,
        next_ovulation: int,
        as_of: int,
        tz_seconds: int = 28800,
    ) -> list[dict[str, int]]:
        replay_calls.append(
            {
                "features": features,
                "starts": starts,
                "ends": ends,
                "cycle_days": cycle_days,
                "period_days": period_days,
                "next_start": next_start,
                "next_end": next_end,
                "next_ovulation": next_ovulation,
                "as_of": as_of,
                "tz_seconds": tz_seconds,
            }
        )
        return _replay_rows()

    fake_client = object()
    result = cycle_refresh.refresh_cycle_cache(
        client=fake_client,
        reader=FakeReader(),
        cache_file=cache_path,
        as_of=as_of_epoch,
        fetch_features_fn=fake_fetch,
        replay_fn=fake_replay,
    )

    assert result["status"] == "ok"
    assert result["source"] == "xiaomi_native_replay"
    assert result["algo_valid"] is True
    assert result["cache_updated"] is True
    assert result["cycle_settings_source"] == "inferred_from_history"

    assert fetch_calls == [{"client": fake_client, "as_of": as_of_epoch, "tz_seconds": 28800}]
    assert replay_calls == [
        {
            "features": [b"feat-1", b"feat-2"],
            "starts": [_sec("2026-08-01"), _sec("2026-09-01")],
            "ends": [_sec("2026-08-05"), _sec("2026-09-05")],
            "cycle_days": 28,
            "period_days": 5,
            "next_start": _sec("2026-09-29"),
            "next_end": _sec("2026-10-03"),
            "next_ovulation": _sec("2026-10-13"),
            "as_of": as_of_epoch,
            "tz_seconds": 28800,
        }
    ]

    assert cache_path.is_file()
    mode = stat.S_IMODE(cache_path.stat().st_mode)
    assert mode == 0o600

    loaded = load_algo_curse_file(cache_path)
    assert loaded["loaded"] is True
    assert loaded["metadata"]["source"] == "xiaomi_native_replay"
    assert loaded["metadata"]["cycle_settings_source"] == "inferred_from_history"

    cycle = predict_xiaomi_cycle(
        _four_cycles(),
        as_of=date(2026, 9, 15),
        algo_curse_load=loaded,
    )
    assert cycle["engine"] == "xiaomi_native_replay"
    assert cycle["source"] == "xiaomi_native_replay"
    assert cycle["ovulation_date"] == "2026-09-14"
    assert cycle["ovulation"]["confirmed"] is False


def test_refresh_cycle_cache_throttles_same_day_and_refreshes_on_new_index_or_day(
    tmp_path: Path,
) -> None:
    cache_path = tmp_path / "cache.json"
    day1_epoch = int(datetime(2026, 9, 15, 9, 0, 0, tzinfo=SHANGHAI).timestamp())
    day1_later = int(datetime(2026, 9, 15, 18, 0, 0, tzinfo=SHANGHAI).timestamp())
    day2_epoch = int(datetime(2026, 9, 16, 8, 0, 0, tzinfo=SHANGHAI).timestamp())
    calls = 0

    def fake_fetch(_client, *, as_of: int, tz_seconds: int = 28800) -> list[bytes]:
        nonlocal calls
        calls += 1
        return [b"f1"]

    def fake_replay(**_kwargs) -> list[dict[str, int]]:
        return _replay_rows()

    reader = FakeReader()
    first = cycle_refresh.refresh_cycle_cache(
        client=object(),
        reader=reader,
        cache_file=cache_path,
        as_of=day1_epoch,
        fetch_features_fn=fake_fetch,
        replay_fn=fake_replay,
    )
    assert first["status"] == "ok"
    assert calls == 1

    # Same day + same latest index -> throttled
    second = cycle_refresh.refresh_cycle_cache(
        client=object(),
        reader=reader,
        cache_file=cache_path,
        as_of=day1_later,
        fetch_features_fn=fake_fetch,
        replay_fn=fake_replay,
    )
    assert second["status"] == "skipped"
    assert second["reason"] == "throttled_same_day_and_index"
    assert calls == 1

    # New temperature index on same day -> refreshes
    reader.latest_temp_at = "2026-09-15T22:00:00+08:00"
    reader.temp_count = 31
    third = cycle_refresh.refresh_cycle_cache(
        client=object(),
        reader=reader,
        cache_file=cache_path,
        as_of=day1_later,
        fetch_features_fn=fake_fetch,
        replay_fn=fake_replay,
    )
    assert third["status"] == "ok"
    assert calls == 2

    # Next Shanghai day -> refreshes even if index unchanged
    fourth = cycle_refresh.refresh_cycle_cache(
        client=object(),
        reader=reader,
        cache_file=cache_path,
        as_of=day2_epoch,
        fetch_features_fn=fake_fetch,
        replay_fn=fake_replay,
    )
    assert fourth["status"] == "ok"
    assert calls == 3


def test_refresh_cycle_cache_rejects_malformed_replay_without_clobbering_existing_cache(
    tmp_path: Path,
) -> None:
    cache_path = tmp_path / "cache.json"
    original = {"source": "xiaomi_native_replay", "rows": _replay_rows()}
    cache_path.write_text(json.dumps(original), encoding="utf-8")

    with pytest.raises(cycle_refresh.CycleRefreshError, match="invalid algo_curse structure"):
        cycle_refresh.refresh_cycle_cache(
            client=object(),
            reader=FakeReader(),
            cache_file=cache_path,
            as_of=int(datetime(2026, 9, 15, 10, 0, 0, tzinfo=SHANGHAI).timestamp()),
            force=True,
            fetch_features_fn=lambda *_args, **_kwargs: [b"f1"],
            replay_fn=lambda **_kwargs: [{"id": 0}],
        )

    assert json.loads(cache_path.read_text(encoding="utf-8")) == original


def test_refresh_cycle_cache_preserves_valid_cache_when_replay_returns_nonzero_status(
    tmp_path: Path,
) -> None:
    cache_path = tmp_path / "cache.json"
    original = {"source": "xiaomi_native_replay", "generated_day": "2026-09-14", "rows": _replay_rows(status=0)}
    cache_path.write_text(json.dumps(original), encoding="utf-8")

    result = cycle_refresh.refresh_cycle_cache(
        client=object(),
        reader=FakeReader(),
        cache_file=cache_path,
        as_of=int(datetime(2026, 9, 15, 10, 0, 0, tzinfo=SHANGHAI).timestamp()),
        force=True,
        fetch_features_fn=lambda *_args, **_kwargs: [b"f1"],
        replay_fn=lambda **_kwargs: _replay_rows(status=1),
    )

    assert result["status"] == "skipped"
    assert result["reason"] == "algo_status_not_success"
    assert result["cache_updated"] is False
    assert result["existing_cache_preserved"] is True
    assert json.loads(cache_path.read_text(encoding="utf-8")) == original


def test_refresh_cycle_cache_refuses_to_overwrite_manual_app_export_file(
    tmp_path: Path,
) -> None:
    manual_export = tmp_path / "manual_algo_curse.json"
    manual_rows = _replay_rows(status=0)
    manual_export.write_text(json.dumps(manual_rows), encoding="utf-8")

    with pytest.raises(cycle_refresh.CycleRefreshError, match="refusing to overwrite"):
        cycle_refresh.refresh_cycle_cache(
            client=object(),
            reader=FakeReader(),
            cache_file=manual_export,
            as_of=int(datetime(2026, 9, 15, 10, 0, 0, tzinfo=SHANGHAI).timestamp()),
            force=True,
            fetch_features_fn=lambda *_args, **_kwargs: [b"f1"],
            replay_fn=lambda **_kwargs: _replay_rows(status=0),
        )

    assert json.loads(manual_export.read_text(encoding="utf-8")) == manual_rows


def test_auto_sync_runs_cycle_refresh_conditionally_and_never_blocks_on_failure(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    class Settings:
        supabase_url = "https://project.supabase.co"
        supabase_service_role_key = "service-role"
        credentials_file = "credentials.json"
        region = "cn"

    class Client:
        def __init__(self, settings, credentials):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

    class SyncRes:
        health = type("H", (), {"discovered_keys": ["temperature_characteristic"], "new_keys": []})()
        diet = None
        workout = None

    monkeypatch.setattr(auto_sync, "load_settings", lambda: Settings())
    monkeypatch.setattr(auto_sync, "load_credentials", lambda *args: object())
    monkeypatch.setattr(auto_sync, "TemperatureAwareStore", lambda **kwargs: object())
    monkeypatch.setattr(auto_sync, "XiaomiHealthClient", Client)
    monkeypatch.setattr(auto_sync, "run_recent_sync", lambda **kwargs: SyncRes())
    monkeypatch.setattr(auto_sync, "check_pending_sleep_report", lambda: None)

    refresh_calls: list[dict[str, object]] = []

    def fake_refresh(**kwargs):
        refresh_calls.append(kwargs)
        raise RuntimeError("replay boom")

    monkeypatch.setattr(auto_sync, "refresh_cycle_cache", fake_refresh)

    # 1. Without MI_HEALTH_MENSTRUAL_APK -> not called
    monkeypatch.delenv("MI_HEALTH_MENSTRUAL_APK", raising=False)
    code = auto_sync.run(
        argparse.Namespace(recent_window_hours=24, latest_limit=30, selected_keys=None)
    )
    assert code == 0
    assert refresh_calls == []

    # 2. With APK set but non-temperature key selected -> not called
    monkeypatch.setenv("MI_HEALTH_MENSTRUAL_APK", "/fake/app.apk")
    code = auto_sync.run(
        argparse.Namespace(recent_window_hours=24, latest_limit=30, selected_keys=["steps"])
    )
    assert code == 0
    assert refresh_calls == []

    # 3. With APK set and temperature included -> called; failure does not fail auto_sync
    capsys.readouterr()
    code = auto_sync.run(
        argparse.Namespace(
            recent_window_hours=24,
            latest_limit=30,
            selected_keys=["temperature_characteristic"],
        )
    )
    assert code == 0
    assert len(refresh_calls) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "ok"
    assert out["cycle_refresh"] == {"status": "failed", "error_type": "RuntimeError"}


def test_standalone_cli_requires_apk_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MI_HEALTH_MENSTRUAL_APK", raising=False)
    monkeypatch.setattr(
        cycle_refresh,
        "load_settings",
        lambda: type(
            "S",
            (),
            {"supabase_url": "https://project.supabase.co", "supabase_service_role_key": "k"},
        )(),
    )
    args = cycle_refresh.build_parser().parse_args([])
    assert cycle_refresh.run(args) == 2


def test_fetch_curse_setting_strips_pii_paginates_and_degrades_cleanly() -> None:
    from mi_health_link.xiaomi import XiaomiResponse

    class PaginatedClient:
        def __init__(self) -> None:
            self.calls: list[dict[str, object]] = []

        def get_user_device_settings(self, **kwargs):
            self.calls.append(kwargs)
            if kwargs["last_id"] == 0:
                return XiaomiResponse(
                    status_code=200,
                    json_data={
                        "code": 0,
                        "result": {
                            "last_id": 12,
                            "datas": [{"key": "healthData", "value": "{}"}],
                        },
                    },
                    text="{}",
                )
            return XiaomiResponse(
                status_code=200,
                json_data={
                    "code": 0,
                    "result": {
                        "last_id": -1,
                        "datas": [
                            {
                                "key": "curse",
                                "value": json.dumps(
                                    {
                                        "userId": "secret-uid-123",
                                        "id": "secret-id",
                                        "lastMenstrualTime": 1790000000000,
                                        "appPush": True,
                                        "menstrualCycle": 29,
                                        "estimatedMenstrualDays": 0,
                                        "intelligentPrediction": 1,
                                        "algoIntelligentPrediction": 1,
                                    }
                                ),
                            }
                        ],
                    },
                },
                text="{}",
            )

    client = PaginatedClient()
    setting = cycle_refresh.fetch_curse_setting(client)
    assert len(client.calls) == 2
    assert setting == {
        "available": True,
        "status": "ok",
        "configured_cycle_days": 29,
        "configured_period_days": 5,
        "prediction_enabled": True,
        "algo_prediction_enabled": True,
    }
    assert "userId" not in json.dumps(setting)
    assert "lastMenstrualTime" not in json.dumps(setting)

    class ErrorClient:
        def get_user_device_settings(self, **_kwargs):
            return XiaomiResponse(status_code=401, json_data=None, text="")

    degraded = cycle_refresh.fetch_curse_setting(ErrorClient())
    assert degraded == {
        "available": False,
        "status": "fetch_failed",
        "error": "http_401",
    }


def test_get_user_device_settings_strips_healthapp_prefix_when_signing() -> None:
    import base64
    from urllib.parse import parse_qs
    import httpx
    from mi_health_link.config import Settings, XiaomiCredentials
    from mi_health_link.crypto import rc4_xiaomi, sign_payload, signed_nonce
    from mi_health_link.xiaomi import XiaomiHealthClient

    ssecurity = base64.b64encode(b"0123456789abcdef").decode("ascii")
    seen: list[tuple[str, dict[str, str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        form = {k: v[0] for k, v in parse_qs(request.content.decode("utf-8")).items()}
        seen.append((request.url.path, form))
        sn = signed_nonce(ssecurity, form["_nonce"])
        plaintext = '{"did":"xiaomiwear_app","module":"device_setting","update_time":0,"last_id":0,"limit":20}'
        expected = sign_payload(
            path="/setting/get_user_device_settings",
            plaintext=plaintext,
            ssecurity_b64=ssecurity,
            nonce=form["_nonce"],
        )
        assert form["signature"] == expected.signature
        assert form["rc4_hash__"] == expected.rc4_hash__
        body = base64.b64encode(rc4_xiaomi(sn, b'{"code":0,"result":{"datas":[],"last_id":-1}}')).decode("ascii")
        return httpx.Response(200, text=body)

    settings = Settings(
        supabase_url=None,
        supabase_service_role_key=None,
        credentials_file=Path("/nonexistent"),
        region="cn",
        user_agent="test-agent",
    )
    creds = XiaomiCredentials(
        user_id="123",
        c_user_id=None,
        service_token="tok",
        ssecurity=ssecurity,
        region="cn",
    )
    with XiaomiHealthClient(settings, creds, transport=httpx.MockTransport(handler)) as client:
        resp = client.get_user_device_settings()
    assert resp.status_code == 200
    assert resp.json_data == {"code": 0, "result": {"datas": [], "last_id": -1}}
    assert seen[0][0] == "/healthapp/setting/get_user_device_settings"


def test_refresh_cycle_cache_persists_sanitized_cloud_setting_and_respects_apk_priority(
    tmp_path: Path,
) -> None:
    cache_path = tmp_path / "algo_curse_cache.json"
    as_of_epoch = int(datetime(2026, 9, 15, 9, 30, 0, tzinfo=SHANGHAI).timestamp())
    replay_inputs: list[tuple[int, int]] = []

    def fake_fetch(_client, *, as_of: int, tz_seconds: int = 28800) -> list[bytes]:
        return [b"feat-1"]

    def fake_replay(**kwargs) -> list[dict[str, int]]:
        replay_inputs.append((kwargs["cycle_days"], kwargs["period_days"]))
        return _replay_rows()

    def fake_curse_setting(_client):
        return {
            "available": True,
            "status": "ok",
            "configured_cycle_days": 31,
            "configured_period_days": 6,
            "prediction_enabled": True,
            "algo_prediction_enabled": True,
            "userId": "should-never-persist",
            "lastMenstrualTime": 1790000000000,
        }

    # With 4 cycles (28d, 5d), APK priority keeps history calc (28, 5) for native inputs
    res = cycle_refresh.refresh_cycle_cache(
        client=object(),
        reader=FakeReader(),
        cache_file=cache_path,
        as_of=as_of_epoch,
        fetch_features_fn=fake_fetch,
        fetch_curse_setting_fn=fake_curse_setting,
        replay_fn=fake_replay,
    )
    assert res["status"] == "ok"
    assert res["cloud_setting_available"] is True
    assert res["cycle_settings_source"] == "history_calc_with_cloud_setting"
    assert res["cycle_days_source"] == "history_calc"
    assert res["period_days_source"] == "history_calc"
    assert replay_inputs == [(28, 5)]

    raw_text = cache_path.read_text(encoding="utf-8")
    assert "userId" not in raw_text
    assert "should-never-persist" not in raw_text
    assert "lastMenstrualTime" not in raw_text
    raw_json = json.loads(raw_text)
    assert raw_json["configured_cycle_days"] == 31
    assert raw_json["configured_period_days"] == 6
    assert raw_json["prediction_enabled"] is True
    assert raw_json["algo_prediction_enabled"] is True

    # With <4 starts (2 starts), APK priority uses cloud setting (31, 6) for native inputs
    short_cache = tmp_path / "short_cache.json"
    short_records = [
        _boundary("period_start", "2026-08-01"),
        _boundary("period_end", "2026-08-05"),
        _boundary("period_start", "2026-09-01"),
        _boundary("period_end", "2026-09-05"),
    ]
    res_short = cycle_refresh.refresh_cycle_cache(
        client=object(),
        reader=FakeReader(menstrual=short_records),
        cache_file=short_cache,
        as_of=as_of_epoch,
        fetch_features_fn=fake_fetch,
        fetch_curse_setting_fn=fake_curse_setting,
        replay_fn=fake_replay,
    )
    assert res_short["status"] == "ok"
    assert res_short["cycle_settings_source"] == "xiaomi_cloud_setting"
    assert replay_inputs[-1] == (31, 6)
