from mi_health_link.workout_records import extract_workout_records, workout_table_rows


def test_extract_workout_records_parses_real_xiaomi_value_json():
    payload = {
        "code": 0,
        "result": {
            "sport_records": [
                {
                    "key": "outdoor_running",
                    "sid": "huami.device/abc",
                    "time": 1683114349,
                    "value": "{\"start_time\":1683114349,\"end_time\":1683114713,\"duration\":363,\"calories\":38,\"avg_hrm\":138,\"max_hrm\":155,\"min_hrm\":93,\"distance\":900,\"steps\":823,\"avg_pace\":402}",
                    "watermark": 58969186893825,
                    "category": "running",
                    "zone_offset": 28800,
                }
            ]
        },
    }

    records = extract_workout_records(payload)

    assert len(records) == 1
    record = records[0]
    assert record["sport_type"] == "outdoor_running"
    assert record["category"] == "running"
    assert record["start_time"] == 1683114349
    assert record["end_time"] == 1683114713
    assert record["duration"] == 363
    assert record["distance"] == 900
    assert record["calories"] == 38
    assert record["activity_calories"] == 38
    assert record["total_calories"] is None
    assert record["steps"] == 823
    assert record["avg_heart_rate"] == 138
    assert record["max_heart_rate"] == 155
    assert record["min_heart_rate"] == 93
    assert record["avg_pace"] == 402
    assert record["source_record_id"] == "58969186893825"
    assert record["raw_record"]["sid"] == "huami.device/abc"
    assert record["raw_value"]["distance"] == 900


def test_total_cal_is_preferred_for_workout_total_energy():
    payload = {
        "code": 0,
        "result": {
            "sport_records": [{
                "key": "physical_training",
                "sid": "watch",
                "time": 1787299396,
                "category": "physical_training",
                "watermark": 168243103793200,
                "value": (
                    '{"sport_type":311,"start_time":1787299396,'
                    '"end_time":1787300285,"duration":888,'
                    '"calories":102,"total_cal":119,"avg_hrm":145,'
                    '"max_hrm":170,"min_hrm":95,"train_load":22,'
                    '"recover_time":14,"train_effect":2.5,'
                    '"anaerobic_train_effect":0.5,"training_experience":5}'
                ),
            }]
        },
    }

    record = extract_workout_records(payload)[0]
    assert record["calories"] == 119
    assert record["total_calories"] == 119
    assert record["activity_calories"] == 102
    assert record["training_load"] == 22
    assert record["recover_time"] == 14
    assert record["training_experience"] == 5

    row = workout_table_rows([record])[0]
    assert row["activity_type"] == "physical_training"
    assert row["calories_kcal"] == 119
    assert row["training_load"] == 22
    assert row["recovery_min"] is None
    assert row["raw"]["activity_calories_kcal"] == 102
    assert row["raw"]["recover_time_code"] == 14
    assert row["raw"]["training_experience"] == 5
    assert "raw_record" not in row["raw"]


def test_extract_workout_records_falls_back_when_value_is_missing_or_invalid():
    payload = {
        "code": 0,
        "result": {
            "sport_records": [
                {"key": "walking", "time": 123, "sid": "s1"},
                {"key": "yoga", "time": 456, "sid": "s2", "value": "not-json"},
            ]
        },
    }

    records = extract_workout_records(payload)

    assert records[0]["sport_type"] == "walking"
    assert records[0]["start_time"] == 123
    assert records[0]["source_record_id"] == "s1:walking:123"
    assert records[0]["raw_value"] == {}
    assert records[1]["sport_type"] == "yoga"
    assert records[1]["start_time"] == 456
    assert records[1]["source_record_id"] == "s2:yoga:456"
    assert records[1]["raw_value"] == {}


def test_extract_and_normalize_extended_workout_metrics():
    payload = {
        "code": 0,
        "result": {
            "sport_records": [
                {
                    "key": "outdoor_running",
                    "category": "running",
                    "sid": "watch-1",
                    "time": 1743501600,
                    "watermark": 9900112233,
                    "zone_offset": 28800,
                    "zone_name": "Asia/Shanghai",
                    "value": (
                        '{"sport_type":1,"start_time":1743501600,"end_time":1743505200,'
                        '"duration":3600,"distance":10000,"calories":650,"steps":11200,'
                        '"avg_hrm":152,"max_hrm":181,"min_hrm":88,'
                        '"avg_pace":360,"max_pace":285,"min_pace":420,'
                        '"avg_speed":2.78,"max_speed":5.2,'
                        '"avg_cadence":174,"max_cadence":192,"avg_stride":96,'
                        '"rise_height":124,"fall_height":119,'
                        '"max_altitude":310,"min_altitude":180,"avg_altitude":240,'
                        '"train_effect":3.8,"anaerobic_train_effect":1.7,'
                        '"train_load":132,"train_load_level":3,"recover_time":64800,'
                        '"vo2_max":51,"vitality":18,"hrm_recover_rate":34,'
                        '"hrm_warm_up_duration":300,"hrm_fat_burning_duration":600,'
                        '"hrm_aerobic_duration":1800,"hrm_anaerobic_duration":750,'
                        '"hrm_extreme_duration":150,"hrm_sooth_relax_duration":0,'
                        '"unexpected_secret":"do-not-expose"}'
                    ),
                }
            ]
        },
    }

    record = extract_workout_records(payload)[0]
    assert record["vo2_max"] == 51
    assert record["max_pace"] == 285
    assert record["min_pace"] == 420
    assert record["avg_speed"] == 2.78
    assert record["max_speed"] == 5.2
    assert record["avg_cadence"] == 174
    assert record["max_cadence"] == 192
    assert record["avg_stride"] == 96
    assert record["rise_height"] == 124
    assert record["fall_height"] == 119
    assert record["max_altitude"] == 310
    assert record["min_altitude"] == 180
    assert record["avg_altitude"] == 240
    assert record["train_load_level"] == 3
    assert record["hrm_recover_rate"] == 34
    assert record["hr_zone_durations"] == {
        "warm_up": 300,
        "fat_burning": 600,
        "aerobic": 1800,
        "anaerobic": 750,
        "extreme": 150,
        "sooth_relax": 0,
    }

    row = workout_table_rows([record])[0]
    assert row["vo2_max"] == 51
    assert row["recovery_min"] is None
    assert row["raw"]["recover_time_code"] == 64800
    assert row["raw"]["max_pace"] == 285
    assert row["raw"]["min_pace"] == 420
    assert row["raw"]["avg_speed"] == 2.78
    assert row["raw"]["max_speed"] == 5.2
    assert row["raw"]["avg_cadence"] == 174
    assert row["raw"]["max_cadence"] == 192
    assert row["raw"]["avg_stride"] == 96
    assert row["raw"]["rise_height"] == 124
    assert row["raw"]["fall_height"] == 119
    assert row["raw"]["max_altitude"] == 310
    assert row["raw"]["min_altitude"] == 180
    assert row["raw"]["avg_altitude"] == 240
    assert row["raw"]["train_load_level"] == 3
    assert row["raw"]["hrm_recover_rate"] == 34
    assert row["raw"]["hr_zone_durations"] == {
        "warm_up": 300,
        "fat_burning": 600,
        "aerobic": 1800,
        "anaerobic": 750,
        "extreme": 150,
        "sooth_relax": 0,
    }
    assert "unexpected_secret" not in row["raw"]
    assert "raw_record" not in row["raw"]


def test_workout_extended_fields_validate_vo2_max_and_omit_missing_keys():
    payload = {
        "code": 0,
        "result": {
            "sport_records": [
                {
                    "key": "walking",
                    "category": "walking",
                    "sid": "watch-1",
                    "time": 1743501600,
                    "watermark": 1001,
                    "value": (
                        '{"start_time":1743501600,"end_time":1743502200,"duration":600,'
                        '"vo2_max":0,"min_altitude":-15,"hrm_aerobic_duration":120,'
                        '"hrm_extreme_duration":0,"hrm_anaerobic_duration":-1}'
                    ),
                },
                {
                    "key": "yoga",
                    "category": "yoga",
                    "sid": "watch-1",
                    "time": 1743503600,
                    "watermark": 1002,
                    "value": '{"start_time":1743503600,"end_time":1743504200,"duration":600,"vo2_max":true}',
                },
            ]
        },
    }

    records = extract_workout_records(payload)
    rows = workout_table_rows(records)

    assert records[0]["vo2_max"] is None
    assert rows[0]["vo2_max"] is None
    assert rows[0]["raw"]["min_altitude"] == -15
    assert rows[0]["raw"]["hr_zone_durations"] == {"aerobic": 120, "extreme": 0}
    assert "max_pace" not in rows[0]["raw"]
    assert "avg_cadence" not in rows[0]["raw"]

    assert records[1]["vo2_max"] is None
    assert rows[1]["vo2_max"] is None
    assert "hr_zone_durations" not in rows[1]["raw"]


def test_workout_extended_fields_filter_xiaomi_negative_sentinels():
    payload = {
        "code": 0,
        "result": {
            "sport_records": [
                {
                    "key": "outdoor_running",
                    "category": "running",
                    "sid": "old-watch",
                    "time": 1700000000,
                    "watermark": 2001,
                    "value": (
                        '{"start_time":1700000000,"end_time":1700000600,"duration":600,'
                        '"avg_pace":417,"max_pace":-1000,"min_pace":-1000,'
                        '"avg_speed":-3.6,"max_speed":-3.6,'
                        '"avg_cadence":-1,"max_cadence":-1,"avg_stride":-1,'
                        '"rise_height":-1,"fall_height":-1,'
                        '"avg_altitude":-20000,"max_altitude":-20000,"min_altitude":-154,'
                        '"train_load_level":-1,"hrm_recover_rate":-1}'
                    ),
                }
            ]
        },
    }

    record = extract_workout_records(payload)[0]
    row = workout_table_rows([record])[0]

    for sentinel_field in (
        "max_pace",
        "min_pace",
        "avg_speed",
        "max_speed",
        "avg_cadence",
        "max_cadence",
        "avg_stride",
        "rise_height",
        "fall_height",
        "avg_altitude",
        "max_altitude",
        "train_load_level",
        "hrm_recover_rate",
    ):
        assert record[sentinel_field] is None
        assert sentinel_field not in row["raw"]

    # Real below-sea-level altitude (e.g., Turpan Basin -154m) is still preserved
    assert record["min_altitude"] == -154
    assert row["raw"]["min_altitude"] == -154


def test_workout_table_rows_falls_back_to_legacy_raw_value():
    legacy_record = {
        "source_record_id": "legacy-1",
        "sport_type": "outdoor_running",
        "sport_type_code": 1,
        "category": "running",
        "start_time": 1743501600,
        "end_time": 1743505200,
        "duration": 3600,
        "distance": 10000,
        "calories": 650,
        "raw_value": {
            "vo2_max": 49.5,
            "avg_speed": 2.9,
            "avg_cadence": 178,
            "rise_height": 85,
            "hrm_fat_burning_duration": 900,
            "hrm_aerobic_duration": 2100,
        },
    }

    row = workout_table_rows([legacy_record])[0]
    assert row["vo2_max"] == 49.5
    assert row["raw"]["avg_speed"] == 2.9
    assert row["raw"]["avg_cadence"] == 178
    assert row["raw"]["rise_height"] == 85
    assert row["raw"]["hr_zone_durations"] == {"fat_burning": 900, "aerobic": 2100}
