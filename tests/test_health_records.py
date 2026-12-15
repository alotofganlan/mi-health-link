import json
import pytest

from mi_health_link.health_records import MIN_VALID_RECORD_EPOCH, normalize_data_item


def test_normalize_data_item_parses_value_json_and_preserves_raw():
    item = {
        "sid": "watch",
        "key": "single_temperature",
        "time": 1_700_000_100,
        "update_time": 1_700_000_101,
        "watermark": "wm-1",
        "value": '{"temperature":36.2,"type":1}',
    }

    record = normalize_data_item(item)

    assert record is not None
    assert record["key"] == "single_temperature"
    assert record["time"] == 1_700_000_100
    assert record["sid"] == "watch"
    assert record["watermark"] == "wm-1"
    assert record["value"] == {"temperature": 36.2, "type": 1}
    assert record["raw_item"] == item


def test_normalize_data_item_keeps_non_json_value_losslessly():
    item = {"key": "menstrual_symptoms", "time": 1_700_000_200, "value": "opaque"}

    record = normalize_data_item(item)

    assert record is not None
    assert record["value"] == "opaque"
    assert record["raw_item"] == item


def test_normalize_data_item_rejects_non_dict():
    assert normalize_data_item("bad") is None


@pytest.mark.parametrize(
    "bad_time",
    [0, -100, 100, 978_220_800, 978_220_800_000, "2000-12-31T16:00:00Z", MIN_VALID_RECORD_EPOCH - 1],
)
def test_normalize_data_item_rejects_pre_2010_clock_anomalies(bad_time):
    item = {
        "key": "steps",
        "sid": "watch",
        "time": bad_time,
        "value": '{"steps": 100}',
    }
    assert normalize_data_item(item) is None


def test_normalize_data_item_accepts_2010_boundary_timestamp():
    item = {
        "key": "steps",
        "sid": "watch",
        "time": MIN_VALID_RECORD_EPOCH,
        "value": '{"steps": 0}',
    }
    record = normalize_data_item(item)
    assert record is not None
    assert record["time"] == MIN_VALID_RECORD_EPOCH


def test_normalize_data_item_drops_all_zero_running_and_grade_prediction_records():
    all_zero_grade = {
        "key": "grade_prediction",
        "sid": "watch",
        "time": 1_732_008_287,
        "value": json.dumps({
            "time": 1_732_008_287,
            "five_kilometre_grade_prediction_duration": 0,
            "ten_kilometre_grade_prediction_duration": 0,
            "half_marathon_grade_prediction_duration": 0,
            "full_marathon_grade_prediction_duration": 0,
        }),
    }
    assert normalize_data_item(all_zero_grade) is None

    valid_grade = {
        "key": "grade_prediction",
        "sid": "watch",
        "time": 1_732_008_287,
        "value": json.dumps({
            "time": 1_732_008_287,
            "five_kilometre_grade_prediction_duration": 1520,
            "ten_kilometre_grade_prediction_duration": 0,
            "half_marathon_grade_prediction_duration": 0,
            "full_marathon_grade_prediction_duration": 0,
        }),
    }
    assert normalize_data_item(valid_grade) is not None

    all_zero_rai = {
        "key": "running_ability_index",
        "sid": "watch",
        "time": 1_730_801_596,
        "value": json.dumps({
            "time": 1_730_801_596,
            "running_ability_index": 0,
            "running_ability_level": 0,
        }),
    }
    assert normalize_data_item(all_zero_rai) is None

    valid_rai = {
        "key": "running_ability_index",
        "sid": "watch",
        "time": 1_730_801_596,
        "value": json.dumps({
            "time": 1_730_801_596,
            "running_ability_index": 42.5,
            "running_ability_level": 3,
        }),
    }
    assert normalize_data_item(valid_rai) is not None


@pytest.mark.parametrize(
    ("key", "field", "bad_values", "good_value"),
    [
        ("single_heart_rate", "bpm", [0, -1, 251, None], 68),
        ("single_spo2", "spo2", [0, -1, 101, None], 98),
        ("single_stress", "stress", [0, -5, 101, None], 35),
        ("heart_rate", "bpm", [0, -1, 251], 72),
        ("spo2", "spo2", [0, -1, 101], 97),
        ("weight", "weight", [0, -5.0], 54.2),
    ],
)
def test_normalize_data_item_drops_out_of_range_physiological_readings(
    key: str,
    field: str,
    bad_values: list,
    good_value: int | float,
):
    for bad in bad_values:
        assert (
            normalize_data_item({
                "key": key,
                "sid": "watch",
                "time": 1_750_000_000,
                "value": json.dumps({"time": 1_750_000_000, field: bad}),
            })
            is None
        )
    good = normalize_data_item({
        "key": key,
        "sid": "watch",
        "time": 1_750_000_000,
        "value": json.dumps({"time": 1_750_000_000, field: good_value}),
    })
    assert good is not None
