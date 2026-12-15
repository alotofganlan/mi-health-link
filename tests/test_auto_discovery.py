from datetime import datetime, timezone

import pytest

from mi_health_link.auto_discovery import (
    AutoDiscoveryRunner,
    DiscoveryError,
    HIGH_DENSITY_WINDOW_KEYS,
    HIGH_DENSITY_WINDOW_SECONDS,
    OPT_IN_SYNC_KEYS,
    XiaomiAuthExpiredError,
    extract_latest_keys,
)
from mi_health_link.history_policy import initial_backfill_start_time
from mi_health_link.xiaomi import XiaomiResponse


class FakeClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def encrypted_post(self, path, payload):
        self.calls.append((path, payload))
        return self.responses.pop(0)


class FakeStore:
    def __init__(
        self,
        known=(),
        observed=(),
        backfilled=(),
        progress=None,
        supported=None,
    ):
        self.known = set(known)
        self.observed = set(observed)
        self.backfilled = set(backfilled)
        self.progress = dict(progress or {})
        self.raw = []
        self.discovered = []
        self.normalized = []
        self.supported = set(supported or {
            "sleep",
            "heart_rate",
            "spo2",
            "weight",
            "menstruation",
            "intensity",
        })

    def load_discovered_keys(self):
        return set(self.known)

    def load_observed_keys(self):
        return set(self.observed)

    def remember_discovered_key(self, key):
        self.known.add(key)
        self.discovered.append(key)

    def load_backfilled_keys(self):
        return set(self.backfilled)

    def remember_backfilled_key(self, key):
        self.backfilled.add(key)

    def load_backfill_progress(self, key):
        return self.progress.get(key)

    def remember_backfill_progress(self, key, next_start_time):
        self.progress[key] = next_start_time

    def upsert_normalized_record(self, record):
        if record.get("key") not in self.supported:
            return False
        self.normalized.append(record)
        return True

    def save_raw(self, *, record_type, payload, **kwargs):
        self.raw.append((record_type, payload))
        return f"rid-{len(self.raw)}"


def xr(payload, status=200):
    return XiaomiResponse(
        status_code=status,
        json_data=payload,
        text="",
        request_id="req",
    )


@pytest.mark.parametrize(
    ("key", "expected"),
    [
        ("sleep", 2_000_000_000 - 365 * 86400),
        ("menstruation", 0),
        ("heart_rate", 2_000_000_000 - 30 * 86400),
    ],
)
def test_initial_backfill_start_time_uses_per_key_policy(key, expected):
    assert initial_backfill_start_time(key, 2_000_000_000) == expected


def test_extract_latest_keys_uses_every_data_list_key():
    response = {
        "code": 0,
        "result": {
            "data_list": [
                {"key": "steps", "value": "a"},
                {"key": "sleep", "value": "b"},
                {"key": "steps", "value": "c"},
                {"key": 123},
                {"value": "no-key"},
            ]
        },
    }
    assert extract_latest_keys(response) == ["123", "sleep", "steps"]


def test_supported_latest_and_history_are_normalized_without_raw_envelopes():
    latest = xr({
        "code": 0,
        "result": {
            "data_list": [{
                "key": "heart_rate",
                "sid": "watch",
                "time": 2_000_000_000,
                "value": '{"time":2000000000,"bpm":72,"type":0}',
            }]
        },
    })
    history = xr({
        "code": 0,
        "result": {
            "data_list": [{
                "key": "heart_rate",
                "sid": "watch",
                "time": 1_999_999_940,
                "value": '{"time":1999999940,"bpm":70,"type":0}',
            }],
            "has_more": False,
        },
    })
    store = FakeStore(known={"heart_rate"}, observed={"heart_rate"})
    client = FakeClient([latest, history])

    AutoDiscoveryRunner(
        client=client,
        store=store,
        now=lambda: datetime.fromtimestamp(2_000_000_000, tz=timezone.utc),
        history_window_seconds=30 * 86400 + 1,
    ).run(backfill_start_time=0)

    assert store.raw == []
    assert [record["key"] for record in store.normalized] == [
        "heart_rate",
        "heart_rate",
    ]
    assert store.normalized[0]["value"]["bpm"] == 72


def test_invalid_latest_is_error_and_is_not_persisted_raw():
    store = FakeStore(
        known={"steps"},
        observed={"steps"},
        backfilled={"steps"},
    )
    client = FakeClient([
        xr({"code": -8, "message": "invalid params", "result": None})
    ])

    with pytest.raises(DiscoveryError, match="invalid params"):
        AutoDiscoveryRunner(client=client, store=store).run()

    assert store.raw == []
    assert store.normalized == []


def test_history_backfill_follows_next_key_until_complete():
    latest = xr({
        "code": 0,
        "result": {"data_list": [{"key": "sleep"}]},
    })
    page1 = xr({
        "code": 0,
        "result": {
            "data_list": [{"key": "sleep", "time": 1}],
            "has_more": True,
            "next_key": "cursor-2",
        },
    })
    page2 = xr({
        "code": 0,
        "result": {
            "data_list": [{"key": "sleep", "time": 2}],
            "has_more": False,
        },
    })
    store = FakeStore(known={"sleep"}, observed={"sleep"})
    client = FakeClient([latest, page1, page2])

    AutoDiscoveryRunner(
        client=client,
        store=store,
        now=lambda: datetime(2026, 8, 21, tzinfo=timezone.utc),
        history_window_seconds=10**10,
    ).run(backfill_start_time=0)

    expected_start = 1787270400 - 365 * 86400
    assert client.calls[1][1] == {
        "key": "sleep",
        "start_time": expected_start,
        "end_time": 1787270400,
    }
    assert client.calls[2][1] == {
        "key": "sleep",
        "start_time": expected_start,
        "end_time": 1787270400,
        "next_key": "cursor-2",
    }
    assert store.raw == []
    assert store.backfilled == {"sleep"}


def test_history_is_windowed_checkpointed_and_reports_progress():
    latest = xr({"code": 0, "result": {"data_list": [{"key": "sleep"}]}})
    done = xr({"code": 0, "result": {"data_list": [], "has_more": False}})
    store = FakeStore(known={"sleep"}, observed={"sleep"})
    client = FakeClient([latest, done, done, done])
    events = []

    AutoDiscoveryRunner(
        client=client,
        store=store,
        now=lambda: datetime.fromtimestamp(25, tz=timezone.utc),
        history_window_seconds=10,
        progress=events.append,
    ).run(backfill_start_time=0)

    history_calls = [
        payload for path, payload in client.calls
        if path == "/app/v1/data/get_fitness_data_by_time"
    ]
    assert history_calls == [
        {"key": "sleep", "start_time": 0, "end_time": 9},
        {"key": "sleep", "start_time": 10, "end_time": 19},
        {"key": "sleep", "start_time": 20, "end_time": 25},
    ]
    assert store.progress["sleep"] == 26
    assert any("sleep" in event and "0..9" in event for event in events)
    assert "sleep" in store.backfilled


def test_completed_initial_backfill_still_runs_incrementally_from_checkpoint():
    end_time = 2_000_000_000
    checkpoint = end_time - 5
    latest = xr({"code": 0, "result": {"data_list": [{"key": "sleep"}]}})
    done = xr({"code": 0, "result": {"data_list": [], "has_more": False}})
    store = FakeStore(
        known={"sleep"},
        observed={"sleep"},
        backfilled={"sleep"},
        progress={"sleep": checkpoint},
    )
    client = FakeClient([latest, done])

    AutoDiscoveryRunner(
        client=client,
        store=store,
        now=lambda: datetime.fromtimestamp(end_time, tz=timezone.utc),
        history_window_seconds=10,
    ).run(backfill_start_time=0)

    assert client.calls[-1][1] == {
        "key": "sleep",
        "start_time": checkpoint,
        "end_time": end_time,
    }
    assert store.progress["sleep"] == end_time + 1


def test_unsupported_key_is_skipped_but_successful_history_checkpoint_advances():
    end_time = 2_000_000_000
    key = "future_unknown_metric"
    latest = xr({
        "code": 0,
        "result": {"data_list": [{"key": key, "time": end_time}]},
    })
    history = xr({
        "code": 0,
        "result": {
            "data_list": [{"key": key, "time": end_time - 10}],
            "has_more": False,
        },
    })
    store = FakeStore(
        known={key},
        observed={key},
    )
    client = FakeClient([latest, history])

    AutoDiscoveryRunner(
        client=client,
        store=store,
        now=lambda: datetime.fromtimestamp(end_time, tz=timezone.utc),
        history_window_seconds=30 * 86400 + 1,
    ).run(backfill_start_time=0)

    assert store.normalized == []
    assert store.progress[key] == end_time + 1
    assert key in store.backfilled


def test_extra_key_returned_by_xiaomi_is_registered_and_backfilled():
    end_time = 2_000_000_000
    latest = xr({
        "code": 0,
        "result": {
            "data_list": [{"key": "steps"}, {"key": "new_metric"}]
        },
    })
    history = xr({
        "code": 0,
        "result": {"data_list": [], "has_more": False},
    })
    store = FakeStore(
        known={"steps"},
        observed={"steps"},
        backfilled={"steps"},
        progress={"steps": end_time + 1},
    )
    client = FakeClient([latest, history])

    result = AutoDiscoveryRunner(
        client=client,
        store=store,
        now=lambda: datetime.fromtimestamp(end_time, tz=timezone.utc),
        history_window_seconds=30 * 86400 + 1,
    ).run(backfill_start_time=0)

    assert result.new_keys == ["new_metric"]
    assert "new_metric" in store.known
    assert "new_metric" in store.backfilled
    assert client.calls[-1][1]["start_time"] == end_time - 30 * 86400


def test_no_observed_or_registered_keys_fails_instead_of_sending_empty_request():
    store = FakeStore()
    client = FakeClient([])

    with pytest.raises(DiscoveryError, match="No Xiaomi-observed fitness keys"):
        AutoDiscoveryRunner(client=client, store=store).run()

    assert client.calls == []


def test_xiaomi_401_is_classified_as_xiaomi_auth_expired():
    store = FakeStore(known={"steps"}, observed={"steps"})
    client = FakeClient([
        xr({"code": 401, "message": "unauthorized"}, status=401)
    ])

    with pytest.raises(
        XiaomiAuthExpiredError,
        match="xiaomi_auth_expired",
    ) as raised:
        AutoDiscoveryRunner(client=client, store=store).run()

    assert raised.value.code == "xiaomi_auth_expired"


class _OkHistoryClient:
    def __init__(self):
        self.calls = []

    def encrypted_post(self, path, payload):
        self.calls.append((path, payload))
        return xr({"code": 0, "result": {"data_list": [], "has_more": False}})


def _assert_contiguous_slices(windows, expected_start, expected_end, max_span):
    assert windows, "expected at least one window"
    assert windows[0][0] == expected_start
    assert windows[-1][1] == expected_end
    for index, (start, end) in enumerate(windows):
        assert start <= end
        assert (end - start + 1) <= max_span
        if index > 0:
            assert start == windows[index - 1][1] + 1


@pytest.mark.parametrize("key", sorted(HIGH_DENSITY_WINDOW_KEYS))
def test_high_density_keys_slice_by_at_most_2_days_across_all_entrypoints(key):
    assert HIGH_DENSITY_WINDOW_SECONDS == 2 * 86400
    assert HIGH_DENSITY_WINDOW_KEYS == frozenset({
        "body_momentum",
        "light_sensitivity_value",
    })
    end_time = 2_000_000_000

    # 1. Explicit run() -> _backfill_key (30-day initial policy)
    store_run = FakeStore(known={key}, observed={key})
    client_run = _OkHistoryClient()
    AutoDiscoveryRunner(
        client=client_run,
        store=store_run,
        now=lambda: datetime.fromtimestamp(end_time, tz=timezone.utc),
    ).run(backfill_start_time=0, selected_keys=(key,))
    run_windows = [
        (payload["start_time"], payload["end_time"])
        for path, payload in client_run.calls
        if path.endswith("get_fitness_data_by_time")
    ]
    _assert_contiguous_slices(
        run_windows,
        end_time - 30 * 86400,
        end_time,
        HIGH_DENSITY_WINDOW_SECONDS,
    )
    assert len(run_windows) == 16
    assert store_run.progress[key] == end_time + 1
    assert key in store_run.backfilled

    # 2. sync_range() over 5 days inclusive (exact boundaries, no gap)
    range_start = 1_000
    range_end = range_start + 5 * 86400
    events = []
    client_range = _OkHistoryClient()
    AutoDiscoveryRunner(
        client=client_range,
        store=FakeStore(known={key}, observed={key}),
        progress=events.append,
    ).sync_range(
        selected_keys=(key,),
        start_time=range_start,
        end_time=range_end,
    )
    range_windows = [
        (payload["start_time"], payload["end_time"])
        for _, payload in client_range.calls
    ]
    assert range_windows == [
        (1_000, 173_799),
        (173_800, 346_599),
        (346_600, 433_000),
    ]
    _assert_contiguous_slices(
        range_windows, range_start, range_end, HIGH_DENSITY_WINDOW_SECONDS
    )
    assert f"[range {key}] completed 1000..173799" in events
    assert f"[range {key}] completed 346600..433000" in events

    # 3. sync_recent() over 5 days inclusive
    checked = []
    client_recent = _OkHistoryClient()
    AutoDiscoveryRunner(
        client=client_recent,
        store=FakeStore(known={key}, observed={key}),
        now=lambda: datetime.fromtimestamp(end_time, tz=timezone.utc),
    ).sync_recent(
        selected_keys=(key,),
        recent_window_seconds=5 * 86400,
        on_checked_range=lambda *args: checked.append(args),
    )
    recent_windows = [
        (payload["start_time"], payload["end_time"])
        for path, payload in client_recent.calls
        if path.endswith("get_fitness_data_by_time")
    ]
    _assert_contiguous_slices(
        recent_windows,
        end_time - 5 * 86400,
        end_time,
        HIGH_DENSITY_WINDOW_SECONDS,
    )
    assert len(recent_windows) == 3
    assert checked == [(key, end_time - 5 * 86400, end_time)]

    # 4. Smaller caller-specified history_window_seconds is still honored
    client_small = _OkHistoryClient()
    AutoDiscoveryRunner(
        client=client_small,
        store=FakeStore(known={key}, observed={key}),
        history_window_seconds=86400,
    ).sync_range(
        selected_keys=(key,),
        start_time=0,
        end_time=2 * 86400 - 1,
    )
    assert [
        (payload["start_time"], payload["end_time"])
        for _, payload in client_small.calls
    ] == [(0, 86_399), (86_400, 172_799)]


def test_normal_key_keeps_standard_window_size_for_5_day_range():
    client = _OkHistoryClient()
    AutoDiscoveryRunner(
        client=client,
        store=FakeStore(known={"heart_rate"}, observed={"heart_rate"}),
    ).sync_range(
        selected_keys=("heart_rate",),
        start_time=1_000,
        end_time=1_000 + 5 * 86400,
    )
    assert [
        (payload["start_time"], payload["end_time"])
        for _, payload in client.calls
    ] == [(1_000, 1_000 + 5 * 86400)]


@pytest.mark.parametrize(
    "bad_result",
    [
        {"data_list": [], "has_more": True},
        {"data_list": [], "has_more": True, "next_key": None},
        {"data_list": [], "has_more": True, "next_key": ""},
        {"data_list": [], "has_more": True, "next_key": "   "},
    ],
)
def test_has_more_without_next_key_raises_and_never_marks_coverage(bad_result):
    end_time = 2_000_000_000
    ok_latest = xr({"code": 0, "result": {"data_list": []}})
    truncated = xr({"code": 0, "result": bad_result})

    # 1. run() must raise and must NOT advance checkpoint or mark backfilled
    store_run = FakeStore(known={"body_momentum"}, observed={"body_momentum"})
    with pytest.raises(DiscoveryError, match="has_more=true without next_key"):
        AutoDiscoveryRunner(
            client=FakeClient([ok_latest, truncated]),
            store=store_run,
            now=lambda: datetime.fromtimestamp(end_time, tz=timezone.utc),
        ).run(backfill_start_time=0, selected_keys=("body_momentum",))
    assert "body_momentum" not in store_run.progress
    assert "body_momentum" not in store_run.backfilled

    # 2. sync_range() must raise and must NOT emit range completed
    events = []
    with pytest.raises(DiscoveryError, match="has_more=true without next_key"):
        AutoDiscoveryRunner(
            client=FakeClient([truncated]),
            store=FakeStore(known={"body_momentum"}, observed={"body_momentum"}),
            progress=events.append,
        ).sync_range(
            selected_keys=("body_momentum",),
            start_time=100,
            end_time=200,
        )
    assert not any("completed 100..200" in msg for msg in events)

    # 3. Targeted sync_recent() must raise and must NOT mark checked
    checked_targeted = []
    with pytest.raises(DiscoveryError, match="has_more=true without next_key"):
        AutoDiscoveryRunner(
            client=FakeClient([ok_latest, truncated]),
            store=FakeStore(known={"body_momentum"}, observed={"body_momentum"}),
            now=lambda: datetime.fromtimestamp(end_time, tz=timezone.utc),
        ).sync_recent(
            selected_keys=("body_momentum",),
            recent_window_seconds=3600,
            on_checked_range=lambda *args: checked_targeted.append(args),
        )
    assert checked_targeted == []


def test_unscoped_sync_recent_isolates_has_more_without_next_key_and_skips_coverage():
    end_time = 2_000_000_000
    checked = []

    class PartialTruncatedClient:
        def encrypted_post(self, path, payload):
            if path.endswith("get_latest_fitness_data"):
                return xr({"code": 0, "result": {"data_list": []}})
            if payload["key"] == "steps":
                return xr({"code": 0, "result": {"data_list": [], "has_more": True, "next_key": ""}})
            return xr({"code": 0, "result": {"data_list": [], "has_more": False}})

    res = AutoDiscoveryRunner(
        client=PartialTruncatedClient(),
        store=FakeStore(
            known={"steps", "heart_rate"},
            observed={"steps", "heart_rate"},
        ),
        now=lambda: datetime.fromtimestamp(end_time, tz=timezone.utc),
    ).sync_recent(
        recent_window_seconds=3600,
        on_checked_range=lambda *args: checked.append(args),
    )

    assert "steps" in res.errors
    assert "has_more=true without next_key" in res.errors["steps"]
    assert "heart_rate" not in res.errors
    assert [key for key, _, _ in checked] == ["heart_rate"]


def test_opt_in_high_density_keys_excluded_from_default_sync_but_allowed_explicitly():
    assert OPT_IN_SYNC_KEYS == frozenset({"body_momentum", "light_sensitivity_value"})
    end_time = 2_000_000_000

    # 1. Unscoped run() and sync_recent() skip opt-in keys even if previously discovered
    for mode in ("run", "sync_recent"):
        client = _OkHistoryClient()
        store = FakeStore(
            known={"heart_rate", "body_momentum", "light_sensitivity_value"},
            observed={"heart_rate", "body_momentum", "light_sensitivity_value"},
        )
        runner = AutoDiscoveryRunner(
            client=client,
            store=store,
            now=lambda: datetime.fromtimestamp(end_time, tz=timezone.utc),
        )
        res = (
            runner.run(backfill_start_time=end_time - 3600)
            if mode == "run"
            else runner.sync_recent(recent_window_seconds=3600)
        )
        requested = set()
        for _, payload in client.calls:
            if "params" in payload:
                requested.update(item["key"] for item in payload["params"])
            if "key" in payload:
                requested.add(payload["key"])
        assert requested == {"heart_rate"}
        assert set(res.discovered_keys) == {"heart_rate"}
        assert store.discovered == []

    # 1b. Unscoped sync_recent does not bootstrap opt-in keys from observed set
    store_boot = FakeStore(
        known={"heart_rate"},
        observed={"heart_rate", "body_momentum", "light_sensitivity_value"},
    )
    AutoDiscoveryRunner(
        client=_OkHistoryClient(),
        store=store_boot,
        now=lambda: datetime.fromtimestamp(end_time, tz=timezone.utc),
    ).sync_recent(recent_window_seconds=3600)
    assert store_boot.discovered == []

    # 2. Explicit opt-in sync works even when the store has never observed opt-in keys
    for key in sorted(OPT_IN_SYNC_KEYS):
        client = _OkHistoryClient()
        store = FakeStore(known={"heart_rate"}, observed={"heart_rate"})
        checked = []
        AutoDiscoveryRunner(
            client=client,
            store=store,
            now=lambda: datetime.fromtimestamp(end_time, tz=timezone.utc),
        ).sync_recent(
            selected_keys=(key,),
            recent_window_seconds=3600,
            on_checked_range=lambda *args: checked.append(args),
        )
        assert checked == [(key, end_time - 3600, end_time)]

        range_client = _OkHistoryClient()
        AutoDiscoveryRunner(
            client=range_client,
            store=FakeStore(known={"heart_rate"}, observed={"heart_rate"}),
        ).sync_range(
            selected_keys=(key,),
            start_time=end_time - 3600,
            end_time=end_time,
        )
        assert [p["key"] for _, p in range_client.calls] == [key]


def test_max_history_pages_limit_is_preserved_within_2_day_slice():
    end_time = 2_000_000_000
    checked = []
    page1 = xr({"code": 0, "result": {"data_list": [], "has_more": True, "next_key": "c1"}})
    page2 = xr({"code": 0, "result": {"data_list": [], "has_more": True, "next_key": "c2"}})
    ok_latest = xr({"code": 0, "result": {"data_list": []}})

    with pytest.raises(DiscoveryError, match="exceeded 2 pages"):
        AutoDiscoveryRunner(
            client=FakeClient([ok_latest, page1, page2]),
            store=FakeStore(known={"body_momentum"}, observed={"body_momentum"}),
            now=lambda: datetime.fromtimestamp(end_time, tz=timezone.utc),
            max_history_pages=2,
        ).sync_recent(
            selected_keys=("body_momentum",),
            recent_window_seconds=3600,
            on_checked_range=lambda *args: checked.append(args),
        )

    assert checked == []
