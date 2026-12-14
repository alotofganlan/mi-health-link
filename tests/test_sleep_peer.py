from __future__ import annotations

from datetime import date
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from mi_health_link.config import Settings, XiaomiCredentials
from mi_health_link.sleep_peer import (
    DEFAULT_TIMEOUT_SECONDS,
    SLEEP_DISTRIBUTION_PATH,
    SLEEP_DISTRIBUTION_TYPE,
    SLEEP_PEER_SOURCE,
    UNAVAILABLE_SOURCE,
    USER_PROFILE_PATH,
    USER_PROFILE_SIGN_PATH,
    clear_sleep_peer_cache,
    compute_peer_percentage_from_distribution,
    parse_age_from_profile,
    resolve_age_from_env,
    sleep_peer_percentage,
)
from mi_health_link.xiaomi import XiaomiHealthClient, XiaomiResponse


class FakeXiaomiClient:
    """Synthetic in-memory Xiaomi client recording read-only calls."""

    def __init__(
        self,
        *,
        profile_response: XiaomiResponse | Exception | None = None,
        distribution_response: XiaomiResponse | Exception | None = None,
    ) -> None:
        self.profile_response = profile_response
        self.distribution_response = distribution_response
        self.calls: list[tuple[str, dict[str, Any], str | None]] = []

    def encrypted_post(
        self,
        path: str,
        payload: dict[str, Any],
        *,
        sign_path: str | None = None,
    ) -> XiaomiResponse:
        self.calls.append((path, dict(payload), sign_path))
        if path == USER_PROFILE_PATH:
            if isinstance(self.profile_response, Exception):
                raise self.profile_response
            assert self.profile_response is not None
            return self.profile_response
        if path == SLEEP_DISTRIBUTION_PATH:
            if isinstance(self.distribution_response, Exception):
                raise self.distribution_response
            assert self.distribution_response is not None
            return self.distribution_response
        raise AssertionError(f"Unexpected path: {path}")


@pytest.fixture(autouse=True)
def _clean_env_and_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    clear_sleep_peer_cache()
    for var in (
        "MI_HEALTH_USER_AGE",
        "XIAOMI_USER_AGE",
        "MI_HEALTH_USER_BIRTHDAY",
        "XIAOMI_USER_BIRTHDAY",
        "MI_HEALTH_SLEEP_PEER_TIMEOUT_SECONDS",
    ):
        monkeypatch.delenv(var, raising=False)


def _ok_response(result: dict[str, Any]) -> XiaomiResponse:
    return XiaomiResponse(
        status_code=200,
        json_data={"code": 0, "message": "ok", "result": result},
        text="",
    )


def test_compute_peer_percentage_strictly_less_and_floor() -> None:
    # Synthetic histogram: total = 10_000, strictly < 78 = 5_499 => 54.99% => floor 54
    dist = {
        "45": 1500,
        "77": 3999,
        "78": 2501,
        "90": 1500,
        "100": 500,
    }
    assert compute_peer_percentage_from_distribution(78, dist) == 54
    assert compute_peer_percentage_from_distribution(79, dist) == 80
    assert compute_peer_percentage_from_distribution(0, dist) == 0
    assert compute_peer_percentage_from_distribution(45, dist) == 0
    assert compute_peer_percentage_from_distribution(100, dist) == 95


def test_compute_peer_percentage_invalid_and_empty_distributions() -> None:
    assert compute_peer_percentage_from_distribution(78, {}) is None
    assert compute_peer_percentage_from_distribution(78, {"60": 0, "70": 0}) is None
    assert compute_peer_percentage_from_distribution(78, {"60": -5, "70": 10}) is None
    assert compute_peer_percentage_from_distribution(78, {"bad": 10}) is None
    assert compute_peer_percentage_from_distribution(78, {"60": True}) is None
    assert compute_peer_percentage_from_distribution(True, {"60": 10}) is None  # type: ignore[arg-type]
    assert compute_peer_percentage_from_distribution(-1, {"60": 10}) is None
    assert compute_peer_percentage_from_distribution(101, {"60": 10}) is None


def test_parse_age_from_profile_completed_years_and_no_guess() -> None:
    today = date(2025, 6, 15)
    # Birthday today -> 30
    assert parse_age_from_profile({"birth": "1995-06-15"}, today=today) == 30
    # Birthday tomorrow -> 29
    assert parse_age_from_profile({"birth": "1995-06-16"}, today=today) == 29
    # Alternate formats
    assert parse_age_from_profile({"birth": "1995/05/01"}, today=today) == 30
    assert parse_age_from_profile({"birth": "19950501"}, today=today) == 30
    # Leap-day birthday
    assert parse_age_from_profile({"birth": "2000-02-29"}, today=date(2025, 2, 28)) == 24
    assert parse_age_from_profile({"birth": "2000-02-29"}, today=date(2025, 3, 1)) == 25
    # Future birthday is rejected
    assert parse_age_from_profile({"birth": "2030-01-01"}, today=today) is None
    # Explicit integer age fallback only when valid
    assert parse_age_from_profile({"birth": "", "age": 31}, today=today) == 31
    # Never guess 25 when profile has no real birth or age
    assert parse_age_from_profile({"birth": "", "age": 0}, today=today) is None
    assert parse_age_from_profile({}, today=today) is None


def test_resolve_age_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    ref_day = date(2025, 6, 15)
    assert resolve_age_from_env(today=ref_day) is None

    monkeypatch.setenv("MI_HEALTH_USER_AGE", "34")
    assert resolve_age_from_env(today=ref_day) == 34

    monkeypatch.setenv("MI_HEALTH_USER_AGE", "not-a-number")
    monkeypatch.setenv("MI_HEALTH_USER_BIRTHDAY", "1991-06-01")
    assert resolve_age_from_env(today=ref_day) == 34

    monkeypatch.delenv("MI_HEALTH_USER_AGE")
    monkeypatch.setenv("MI_HEALTH_USER_BIRTHDAY", "2099-01-01")
    assert resolve_age_from_env(today=ref_day) is None


def test_sleep_peer_percentage_fetches_profile_and_distribution() -> None:
    client = FakeXiaomiClient(
        profile_response=_ok_response(
            {
                "id": "synthetic-user-id",
                "name": "Synthetic User",
                "birth": "1993-03-10",
                "age": 32,
                "xiaomi_id": 123456789,
            }
        ),
        distribution_response=_ok_response(
            {
                "sleep_score_user_distribute": {
                    "50": 1800,
                    "77": 3699,
                    "78": 2501,
                    "88": 2000,
                }
            }
        ),
    )

    result = sleep_peer_percentage(78, client=client, as_of=date(2025, 6, 15))

    assert result == {
        "percent": 54,
        "source": SLEEP_PEER_SOURCE,
        "reason": None,
    }
    assert set(result.keys()) == {"percent", "source", "reason"}
    assert client.calls == [
        (USER_PROFILE_PATH, {}, USER_PROFILE_SIGN_PATH),
        (SLEEP_DISTRIBUTION_PATH, {"age": 32, "type": SLEEP_DISTRIBUTION_TYPE}, None),
    ]


def test_sleep_peer_percentage_uses_optional_env_age_without_profile_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MI_HEALTH_USER_AGE", "28")
    client = FakeXiaomiClient(
        profile_response=AssertionError("profile should not be queried when env age is set"),
        distribution_response=_ok_response(
            {
                "sleep_score_user_distribute": {
                    "60": 48,
                    "78": 52,
                }
            }
        ),
    )

    result = sleep_peer_percentage(78, client=client, as_of=date(2025, 6, 15))

    assert result == {
        "percent": 48,
        "source": SLEEP_PEER_SOURCE,
        "reason": None,
    }
    assert client.calls == [
        (SLEEP_DISTRIBUTION_PATH, {"age": 28, "type": SLEEP_DISTRIBUTION_TYPE}, None),
    ]


def test_sleep_peer_percentage_degrades_when_age_missing_no_guess() -> None:
    client = FakeXiaomiClient(
        profile_response=_ok_response({"birth": "", "age": 0}),
        distribution_response=AssertionError("distribution must not be called without real age"),
    )

    result = sleep_peer_percentage(78, client=client, as_of=date(2025, 6, 15))

    assert result == {
        "percent": None,
        "source": UNAVAILABLE_SOURCE,
        "reason": "age_unavailable",
    }
    assert len(client.calls) == 1
    assert client.calls[0][0] == USER_PROFILE_PATH


def test_sleep_peer_percentage_caches_across_scores_and_expires_on_day_or_ttl() -> None:
    now = [1000.0]
    client = FakeXiaomiClient(
        profile_response=_ok_response({"birth": "1995-01-01"}),
        distribution_response=_ok_response(
            {
                "sleep_score_user_distribute": {
                    "55": 45,
                    "78": 25,
                    "90": 30,
                }
            }
        ),
    )

    first = sleep_peer_percentage(
        78,
        client=client,
        as_of=date(2025, 6, 15),
        cache_ttl_seconds=300.0,
        clock=lambda: now[0],
    )
    second = sleep_peer_percentage(
        90,
        client=client,
        as_of=date(2025, 6, 15),
        cache_ttl_seconds=300.0,
        clock=lambda: now[0] + 10.0,
    )

    assert first == {"percent": 45, "source": SLEEP_PEER_SOURCE, "reason": None}
    assert second == {"percent": 70, "source": SLEEP_PEER_SOURCE, "reason": None}
    assert len(client.calls) == 2  # 1 profile + 1 distribution shared across both scores

    # Advancing past TTL triggers a fresh fetch
    now[0] += 301.0
    third = sleep_peer_percentage(
        78,
        client=client,
        as_of=date(2025, 6, 15),
        cache_ttl_seconds=300.0,
        clock=lambda: now[0],
    )
    assert third["percent"] == 45
    assert len(client.calls) == 4


def test_sleep_peer_percentage_failure_cooldown_prevents_frequent_retries() -> None:
    now = [500.0]
    client = FakeXiaomiClient(
        profile_response=_ok_response({"birth": "1995-01-01"}),
        distribution_response=httpx.ReadTimeout("timed out reading https://example.invalid/token=XYZ"),
    )

    first = sleep_peer_percentage(
        78,
        client=client,
        as_of=date(2025, 6, 15),
        failure_cooldown_seconds=60.0,
        clock=lambda: now[0],
    )
    assert first == {
        "percent": None,
        "source": UNAVAILABLE_SOURCE,
        "reason": "distribution_request_timeout",
    }
    assert len(client.calls) == 2

    # Immediate retry within cooldown does not touch network
    second = sleep_peer_percentage(
        78,
        client=client,
        as_of=date(2025, 6, 15),
        failure_cooldown_seconds=60.0,
        clock=lambda: now[0] + 5.0,
    )
    assert second == {
        "percent": None,
        "source": UNAVAILABLE_SOURCE,
        "reason": "request_cooldown",
    }
    assert len(client.calls) == 2

    # After cooldown expires, succeeds cleanly using cached age + fresh distribution
    client.distribution_response = _ok_response(
        {"sleep_score_user_distribute": {"60": 48, "85": 52}}
    )
    now[0] += 61.0
    third = sleep_peer_percentage(
        78,
        client=client,
        as_of=date(2025, 6, 15),
        failure_cooldown_seconds=60.0,
        clock=lambda: now[0],
    )
    assert third == {"percent": 48, "source": SLEEP_PEER_SOURCE, "reason": None}
    assert len(client.calls) == 3


def test_sleep_peer_percentage_enforces_short_timeout_and_restores_client_timeout() -> None:
    observed_timeouts: list[httpx.Timeout] = []

    def handler(request: httpx.Request) -> httpx.Response:
        # Plain JSON response is accepted by XiaomiHealthClient fallback decoder
        if request.url.path == USER_PROFILE_PATH:
            observed_timeouts.append(client.client.timeout)
            return httpx.Response(200, json={"code": 0, "result": {"birth": "1994-04-01"}})
        if request.url.path == SLEEP_DISTRIBUTION_PATH:
            observed_timeouts.append(client.client.timeout)
            return httpx.Response(
                200,
                json={"code": 0, "result": {"sleep_score_user_distribute": {"65": 62, "85": 38}}},
            )
        return httpx.Response(404, json={"code": -1})

    settings = Settings(
        supabase_url=None,
        supabase_service_role_key=None,
        credentials_file=Path("/nonexistent"),
        region="cn",
        user_agent="test-agent",
    )
    creds = XiaomiCredentials(
        user_id="10001",
        c_user_id=None,
        service_token="synthetic-service-token",
        ssecurity="AAAAAAAAAAAAAAAAAAAAAA==",
        region="cn",
    )

    with XiaomiHealthClient(
        settings,
        creds,
        transport=httpx.MockTransport(handler),
        retry_progress=lambda _msg: None,
    ) as client:
        original_timeout = client.client.timeout
        result = sleep_peer_percentage(78, client=client, timeout=2.5, as_of=date(2025, 6, 15))
        assert client.client.timeout == original_timeout

    assert result == {"percent": 62, "source": SLEEP_PEER_SOURCE, "reason": None}
    assert len(observed_timeouts) == 2
    assert all(t == httpx.Timeout(2.5) for t in observed_timeouts)
    assert DEFAULT_TIMEOUT_SECONDS <= 10.0


def test_sleep_peer_percentage_never_leaks_secrets_or_personal_info(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    secret_tokens = [
        "SYNTHETIC_SERVICE_TOKEN_999",
        "SYNTHETIC_SSECURITY_KEY",
        "1991-08-19",
        "Synthetic Real Name",
        "synthetic-secret-path.json",
    ]

    # Case 1: Exception containing sensitive strings
    client = FakeXiaomiClient(
        profile_response=RuntimeError(
            "failed for Synthetic Real Name birth=1991-08-19 token=SYNTHETIC_SERVICE_TOKEN_999"
        )
    )
    res1 = sleep_peer_percentage(78, client=client, use_cache=False)
    assert res1 == {
        "percent": None,
        "source": UNAVAILABLE_SOURCE,
        "reason": "profile_request_failed",
    }

    # Case 2: Non-200 response containing sensitive message
    client2 = FakeXiaomiClient(
        profile_response=XiaomiResponse(
            status_code=500,
            json_data={"code": 500, "message": "SYNTHETIC_SSECURITY_KEY 1991-08-19"},
            text="SYNTHETIC_SSECURITY_KEY 1991-08-19",
        )
    )
    res2 = sleep_peer_percentage(78, client=client2, use_cache=False)
    assert res2 == {
        "percent": None,
        "source": UNAVAILABLE_SOURCE,
        "reason": "profile_request_failed",
    }

    # Case 3: Missing credentials file never leaks path or contacts network
    missing_creds = tmp_path / "synthetic-secret-path.json"
    monkeypatch.setenv("XIAOMI_CREDENTIALS_FILE", str(missing_creds))
    res3 = sleep_peer_percentage(78, use_cache=False)
    assert res3 == {
        "percent": None,
        "source": UNAVAILABLE_SOURCE,
        "reason": "credentials_unavailable",
    }

    # Case 4: Invalid score never touches client or leaks input
    res4 = sleep_peer_percentage(-5, client=client, use_cache=False)
    assert res4 == {
        "percent": None,
        "source": UNAVAILABLE_SOURCE,
        "reason": "invalid_score",
    }

    captured = capsys.readouterr()
    combined = json.dumps([res1, res2, res3, res4]) + captured.out + captured.err
    for token in secret_tokens:
        assert token not in combined


def test_sleep_peer_percentage_handles_auth_and_empty_distribution_and_day_rollover() -> None:
    now = [2000.0]

    # Auth failure (401)
    auth_client = FakeXiaomiClient(
        profile_response=XiaomiResponse(status_code=401, json_data=None, text="unauthorized"),
    )
    assert sleep_peer_percentage(78, client=auth_client, use_cache=False) == {
        "percent": None,
        "source": UNAVAILABLE_SOURCE,
        "reason": "profile_auth_failed",
    }

    # Empty distribution
    empty_client = FakeXiaomiClient(
        profile_response=_ok_response({"birth": "1995-01-01"}),
        distribution_response=_ok_response({"sleep_score_user_distribute": {}}),
    )
    assert sleep_peer_percentage(78, client=empty_client, use_cache=False) == {
        "percent": None,
        "source": UNAVAILABLE_SOURCE,
        "reason": "empty_distribution",
    }

    # Day rollover invalidates cache even within TTL
    rollover_client = FakeXiaomiClient(
        profile_response=_ok_response({"birth": "1995-06-16"}),
        distribution_response=_ok_response({"sleep_score_user_distribute": {"60": 58, "85": 42}}),
    )
    r1 = sleep_peer_percentage(
        78,
        client=rollover_client,
        as_of=date(2025, 6, 15),
        cache_ttl_seconds=3600.0,
        clock=lambda: now[0],
    )
    assert r1["percent"] == 58
    assert rollover_client.calls[-1][1] == {"age": 29, "type": 1}

    # Next day (birthday) invalidates cached age & histogram -> age updates to 30
    r2 = sleep_peer_percentage(
        78,
        client=rollover_client,
        as_of=date(2025, 6, 16),
        cache_ttl_seconds=3600.0,
        clock=lambda: now[0] + 5.0,
    )
    assert r2["percent"] == 58
    assert rollover_client.calls[-1][1] == {"age": 30, "type": 1}
    assert len(rollover_client.calls) == 4
