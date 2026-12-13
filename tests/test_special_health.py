from __future__ import annotations

import json
from typing import Any

import pytest

from mi_health_link.auto_discovery import DiscoveryError, XiaomiAuthExpiredError
import mi_health_link.special_health as special_health
from mi_health_link.special_health import (
    MEDICAL_DATA_BY_TIME_PATH,
    PROJECT_DATA_BY_TIME_PATH,
    SPECIAL_KEYS,
    STAT_DATA_BY_TIME_PATH,
    normalize_special_item,
    sync_special_window,
)
import mi_health_link.supabase_store as supabase_store
from mi_health_link.xiaomi import XiaomiResponse


class FakeClient:
    def __init__(self, responses: list[XiaomiResponse]) -> None:
        self._responses = list(responses)
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def encrypted_post(self, path: str, payload: dict[str, Any]) -> XiaomiResponse:
        self.calls.append((path, dict(payload)))
        if not self._responses:
            raise AssertionError("Unexpected extra encrypted_post call")
        return self._responses.pop(0)


class FakeStore:
    def __init__(self) -> None:
        self.batches: list[list[dict[str, Any]]] = []
        self.records: list[dict[str, Any]] = []

    def upsert_normalized_records(self, records: list[dict[str, Any]]) -> int:
        batch = list(records)
        self.batches.append(batch)
        self.records.extend(batch)
        return len(batch)


def _ok_response(
    data_list: list[dict[str, Any]],
    *,
    has_more: bool = False,
    next_key: str = "",
) -> XiaomiResponse:
    body = {
        "code": 0,
        "result": {
            "data_list": data_list,
            "has_more": has_more,
            "next_key": next_key,
        },
    }
    return XiaomiResponse(status_code=200, json_data=body, text=json.dumps(body))


def test_special_keys_exact_membership() -> None:
    assert SPECIAL_KEYS == frozenset(
        {
            "sleep_animal",
            "sleep_diary",
            "sleep_wake_circle",
            "mc_ecg",
            "mc_blood_pressure",
        }
    )


def test_sync_special_window_routes_endpoints_paginates_and_dedupes() -> None:
    # 1. sleep_animal: 2 pages, recalculation watermark drift still yields stable dedup ID
    animal_client = FakeClient(
        [
            _ok_response(
                [
                    {
                        "key": "sleep_animal",
                        "tag": "sleep_stat",
                        "time": 1760000000,
                        "watermark": 176000000011111,
                        "value": json.dumps(
                            {
                                "animal_type": 4,
                                "stat_time": 1760030000,
                                "sample_dates": [1759500000, 1759586400],
                                "userId": "should-strip",
                            }
                        ),
                    }
                ],
                has_more=True,
                next_key="cursor-1",
            ),
            _ok_response(
                [
                    # Duplicate of page-1 record with a newer watermark & stat_time
                    {
                        "key": "sleep_animal",
                        "tag": "sleep_stat",
                        "time": 1760000000,
                        "watermark": 176000000099999,
                        "value": json.dumps(
                            {
                                "animal_type": 4,
                                "stat_time": 1760040000,
                                "sample_dates": [1759500000, 1759586400],
                            }
                        ),
                    },
                    {
                        "key": "sleep_animal",
                        "tag": "sleep_stat",
                        "time": 1762592000,
                        "watermark": 176259200011111,
                        "value": json.dumps(
                            {
                                "animal_type": 2,
                                "stat_time": 1762620000,
                                "sample_dates": [1762100000],
                            }
                        ),
                    },
                ],
                has_more=False,
                next_key="",
            ),
        ]
    )
    store = FakeStore()
    count = sync_special_window(
        client=animal_client,
        store=store,
        key="sleep_animal",
        start_time=1750000000,
        end_time=1770000000,
    )

    assert count == 2
    assert animal_client.calls == [
        (
            STAT_DATA_BY_TIME_PATH,
            {
                "key": "sleep_animal",
                "tag": "sleep_stat",
                "start_time": 1750000000,
                "end_time": 1770000000,
                "limit": 50,
                "reverse": True,
            },
        ),
        (
            STAT_DATA_BY_TIME_PATH,
            {
                "key": "sleep_animal",
                "tag": "sleep_stat",
                "start_time": 1750000000,
                "end_time": 1770000000,
                "limit": 50,
                "reverse": True,
                "next_key": "cursor-1",
            },
        ),
    ]
    assert store.records[0]["source_record_id"] == "stat:sleep_stat:sleep_animal:1760000000"
    assert store.records[1]["source_record_id"] == "stat:sleep_stat:sleep_animal:1760000000"
    assert store.records[0]["watermark"] == store.records[0]["source_record_id"]
    assert store.records[0]["sid"] is None
    assert store.records[0]["metrics"]["animal_type"] == "night_owl"
    assert store.records[0]["metrics"]["sample_date_count"] == 2
    assert store.records[0]["update_time"] == 1760030000
    assert "userId" not in json.dumps(store.records)


def test_project_keys_handle_zero_watermarks_strip_sid_and_skip_deleted() -> None:
    diary_client = FakeClient(
        [
            _ok_response(
                [
                    {
                        "key": "sleep_diary",
                        "project_id": 1000,
                        "sid": "9988776655",
                        "time": 1760000000,
                        "update_time": 1760003600,
                        "zone_offset": 28800,
                        "deleted": False,
                        "watermark": 0,
                        "value": json.dumps(
                            {
                                "sleep_quality": 4,
                                "insomnia_difficulty": 1,
                                "fall_asleep_duration_after_turnning_off_lights": 15,
                                "nap_situation": [{"bedtime": 1760010000, "wake_up_time": 1760011800}],
                                "did": "secret-device",
                            }
                        ),
                    },
                    {
                        "key": "sleep_diary",
                        "project_id": 1000,
                        "sid": "9988776655",
                        "time": 1760086400,
                        "update_time": 1760090000,
                        "zone_offset": 28800,
                        "deleted": False,
                        "watermark": 0,
                        "value": json.dumps({"sleep_quality": 3}),
                    },
                    {
                        "key": "sleep_diary",
                        "project_id": 1000,
                        "sid": "9988776655",
                        "time": 1760172800,
                        "update_time": 1760176400,
                        "zone_offset": 28800,
                        "deleted": True,
                        "watermark": 0,
                        "value": json.dumps({"sleep_quality": 2}),
                    },
                ]
            )
        ]
    )
    diary_store = FakeStore()
    diary_count = sync_special_window(
        client=diary_client,
        store=diary_store,
        key="sleep_diary",
        start_time=0,
        end_time=1770000000,
    )

    assert diary_count == 2
    assert diary_client.calls[0][0] == PROJECT_DATA_BY_TIME_PATH
    assert diary_client.calls[0][1]["limit"] == 30
    ids = [r["source_record_id"] for r in diary_store.records]
    assert ids == [
        "project:1000:sleep_diary:1760000000",
        "project:1000:sleep_diary:1760086400",
    ]
    assert all(r["sid"] is None for r in diary_store.records)
    assert "9988776655" not in json.dumps(diary_store.records)
    assert "secret-device" not in json.dumps(diary_store.records)
    assert diary_store.records[0]["metrics"]["fall_asleep_duration_after_lights_off"] == 15

    rhythm_client = FakeClient(
        [
            _ok_response(
                [
                    {
                        "key": "sleep_wake_circle",
                        "project_id": 1000,
                        "sid": "9988776655",
                        "time": 1760000000,
                        "update_time": 1760001000,
                        "zone_offset": 28800,
                        "deleted": False,
                        "watermark": 0,
                        "value": json.dumps({"cycle_day": 14, "status": 1}),
                    }
                ]
            )
        ]
    )
    rhythm_store = FakeStore()
    assert (
        sync_special_window(
            client=rhythm_client,
            store=rhythm_store,
            key="sleep_wake_circle",
            start_time=0,
            end_time=1770000000,
        )
        == 1
    )
    assert rhythm_store.records[0]["source_record_id"] == "project:1000:sleep_wake_circle:1760000000"
    assert rhythm_store.records[0]["metrics"] == {"cycle_day": 14, "status": 1, "project_id": 1000}


def test_medical_keys_use_accurate_measure_time_and_strip_download_urls() -> None:
    ecg_client = FakeClient(
        [
            _ok_response(
                [
                    {
                        "key": "mc_ecg",
                        "sid": "device-serial-01",
                        "time": 1760000100,
                        "update_time": 1760000200,
                        "zone_offset": 28800,
                        "watermark": 123456789,
                        "value": json.dumps(
                            {
                                "start_measure_time": 1760000050000,  # ms -> s
                                "avg_hr": 72,
                                "analysis_result": 1,
                                "measurement_duration": 30,
                                "sample_rate": 500,
                                "file_url": "https://fds.example.com/private-ecg.bin",
                                "obj_key": "ecg/raw/12345",
                                "user_id": "u-999",
                            }
                        ),
                    }
                ]
            )
        ]
    )
    ecg_store = FakeStore()
    assert (
        sync_special_window(
            client=ecg_client,
            store=ecg_store,
            key="mc_ecg",
            start_time=1750000000,
            end_time=1770000000,
        )
        == 1
    )
    assert ecg_client.calls[0][0] == MEDICAL_DATA_BY_TIME_PATH
    assert "limit" not in ecg_client.calls[0][1]
    rec = ecg_store.records[0]
    assert rec["time"] == 1760000050
    assert rec["source_record_id"] == "medical:mc_ecg:1760000050"
    assert rec["sid"] is None
    serialized = json.dumps(rec)
    for forbidden in ("device-serial-01", "fds.example.com", "ecg/raw/12345", "u-999", "file_url", "obj_key"):
        assert forbidden not in serialized
    assert rec["metrics"]["avg_hr"] == 72
    assert rec["metrics"]["analysis_result"] == 1


def test_valid_empty_result_distinguished_from_failures() -> None:
    # Valid empty result returns 0 and never calls upsert_normalized_records
    empty_client = FakeClient([_ok_response([])])
    empty_store = FakeStore()
    assert (
        sync_special_window(
            client=empty_client,
            store=empty_store,
            key="mc_blood_pressure",
            start_time=0,
            end_time=1770000000,
        )
        == 0
    )
    assert empty_store.batches == []

    # 401 -> XiaomiAuthExpiredError
    with pytest.raises(XiaomiAuthExpiredError):
        sync_special_window(
            client=FakeClient([XiaomiResponse(status_code=401, json_data=None, text="unauthorized")]),
            store=FakeStore(),
            key="mc_ecg",
            start_time=0,
            end_time=100,
        )

    # HTTP 500 -> DiscoveryError
    with pytest.raises(DiscoveryError, match="HTTP 500"):
        sync_special_window(
            client=FakeClient([XiaomiResponse(status_code=500, json_data=None, text="err")]),
            store=FakeStore(),
            key="mc_ecg",
            start_time=0,
            end_time=100,
        )

    # Non-JSON -> DiscoveryError
    with pytest.raises(DiscoveryError, match="non-JSON"):
        sync_special_window(
            client=FakeClient([XiaomiResponse(status_code=200, json_data=None, text="oops")]),
            store=FakeStore(),
            key="sleep_animal",
            start_time=0,
            end_time=100,
        )

    # Non-zero API code -> DiscoveryError
    with pytest.raises(DiscoveryError, match="denied"):
        sync_special_window(
            client=FakeClient(
                [XiaomiResponse(status_code=200, json_data={"code": -1, "message": "denied"}, text="{}")]
            ),
            store=FakeStore(),
            key="sleep_diary",
            start_time=0,
            end_time=100,
        )

    # Valid empty result with explicit null data_list (sleep_animal 24h empty window shape)
    null_empty_client = FakeClient(
        [
            XiaomiResponse(
                status_code=200,
                json_data={
                    "code": 0,
                    "message": "ok",
                    "result": {"data_list": None, "has_more": False, "next_key": ""},
                },
                text='{"code":0,"message":"ok","result":{"data_list":null,"has_more":false,"next_key":""}}',
            )
        ]
    )
    null_empty_store = FakeStore()
    assert (
        sync_special_window(
            client=null_empty_client,
            store=null_empty_store,
            key="sleep_animal",
            start_time=1760000000,
            end_time=1760086400,
        )
        == 0
    )
    assert null_empty_store.batches == []

    # Null data_list without strict empty-final-page pagination MUST still fail
    for bad_result in (
        {"data_list": None},
        {"data_list": None, "has_more": True, "next_key": "c1"},
        {"data_list": None, "has_more": False, "next_key": "c1"},
        {"data_list": None, "has_more": None, "next_key": ""},
    ):
        with pytest.raises(DiscoveryError, match="null data_list"):
            sync_special_window(
                client=FakeClient(
                    [XiaomiResponse(status_code=200, json_data={"code": 0, "result": bad_result}, text="{}")]
                ),
                store=FakeStore(),
                key="sleep_animal",
                start_time=0,
                end_time=100,
            )

    # Non-list non-null data_list MUST still fail
    with pytest.raises(DiscoveryError, match="missing data_list"):
        sync_special_window(
            client=FakeClient(
                [
                    XiaomiResponse(
                        status_code=200,
                        json_data={"code": 0, "result": {"data_list": {}, "has_more": False, "next_key": ""}},
                        text="{}",
                    )
                ]
            ),
            store=FakeStore(),
            key="sleep_animal",
            start_time=0,
            end_time=100,
        )

    # Missing result or data_list -> DiscoveryError (never mistaken for valid empty)
    with pytest.raises(DiscoveryError, match="missing result"):
        sync_special_window(
            client=FakeClient([XiaomiResponse(status_code=200, json_data={"code": 0}, text="{}")]),
            store=FakeStore(),
            key="sleep_wake_circle",
            start_time=0,
            end_time=100,
        )
    with pytest.raises(DiscoveryError, match="missing data_list"):
        sync_special_window(
            client=FakeClient(
                [XiaomiResponse(status_code=200, json_data={"code": 0, "result": {}}, text="{}")]
            ),
            store=FakeStore(),
            key="sleep_wake_circle",
            start_time=0,
            end_time=100,
        )


def test_pagination_guards_and_argument_validation() -> None:
    # has_more=True without next_key -> DiscoveryError
    with pytest.raises(DiscoveryError, match="has_more without next_key"):
        sync_special_window(
            client=FakeClient([_ok_response([], has_more=True, next_key="")]),
            store=FakeStore(),
            key="sleep_animal",
            start_time=0,
            end_time=100,
        )

    # Cursor loop -> DiscoveryError
    with pytest.raises(DiscoveryError, match="cursor loop"):
        sync_special_window(
            client=FakeClient(
                [
                    _ok_response([], has_more=True, next_key="c1"),
                    _ok_response([], has_more=True, next_key="c1"),
                ]
            ),
            store=FakeStore(),
            key="sleep_diary",
            start_time=0,
            end_time=100,
        )

    # Exceeded max_pages -> DiscoveryError
    with pytest.raises(DiscoveryError, match="exceeded 2 pages"):
        sync_special_window(
            client=FakeClient(
                [
                    _ok_response([], has_more=True, next_key="c1"),
                    _ok_response([], has_more=True, next_key="c2"),
                ]
            ),
            store=FakeStore(),
            key="sleep_diary",
            start_time=0,
            end_time=100,
            max_pages=2,
        )

    # Invalid arguments
    with pytest.raises(ValueError, match="Unsupported special health key"):
        sync_special_window(
            client=FakeClient([]),
            store=FakeStore(),
            key="heart_rate",
            start_time=0,
            end_time=100,
        )
    with pytest.raises(ValueError, match="non-negative"):
        sync_special_window(
            client=FakeClient([]),
            store=FakeStore(),
            key="sleep_animal",
            start_time=-1,
            end_time=100,
        )
    with pytest.raises(ValueError, match="greater than or equal"):
        sync_special_window(
            client=FakeClient([]),
            store=FakeStore(),
            key="sleep_animal",
            start_time=200,
            end_time=100,
        )


def test_normalized_records_compatible_with_supabase_health_records_writer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        supabase_store,
        "GENERIC_NORMALIZED_KEYS",
        supabase_store.GENERIC_NORMALIZED_KEYS | SPECIAL_KEYS,
    )
    store = supabase_store.SupabaseStore(url="https://example.supabase.co", service_role_key="sb_secret_test")

    rec = normalize_special_item(
        "sleep_diary",
        {
            "key": "sleep_diary",
            "project_id": 1000,
            "sid": "123456",
            "time": 1760000000,
            "update_time": 1760003600,
            "zone_offset": 28800,
            "deleted": False,
            "watermark": 0,
            "value": json.dumps({"sleep_quality": 4}),
        },
    )
    assert rec is not None
    write = store._write_for_record(rec)
    assert write is not None
    table, on_conflict, body = write
    assert table == "health_records"
    assert on_conflict == "source,key,source_record_id"
    assert body["key"] == "sleep_diary"
    assert body["source_record_id"] == "project:1000:sleep_diary:1760000000"
    assert body["measured_at"] == "2025-10-09T08:53:20+00:00"
    assert body["source_updated_at"] == "2025-10-09T09:53:20+00:00"
    assert body["sid"] is None
    assert body["metrics"] == {"sleep_quality": 4, "project_id": 1000}


def test_within_page_dedupe_keeps_latest_update_time() -> None:
    client = FakeClient(
        [
            _ok_response(
                [
                    {
                        "key": "sleep_diary",
                        "project_id": 1000,
                        "time": 1760000000,
                        "update_time": 1760001000,
                        "watermark": 0,
                        "value": json.dumps({"sleep_quality": 2}),
                    },
                    {
                        "key": "sleep_diary",
                        "project_id": 1000,
                        "time": 1760000000,
                        "update_time": 1760005000,
                        "watermark": 0,
                        "value": json.dumps({"sleep_quality": 5}),
                    },
                ]
            )
        ]
    )
    store = FakeStore()
    assert sync_special_window(client=client, store=store, key="sleep_diary", start_time=0, end_time=1770000000) == 1
    assert len(store.records) == 1
    assert store.records[0]["metrics"]["sleep_quality"] == 5
