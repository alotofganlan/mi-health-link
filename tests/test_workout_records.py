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
                        '"vo2_max":0,"min_altitude":15,"hrm_aerobic_duration":120,'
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
    assert rows[0]["raw"]["min_altitude"] == 15
    assert rows[0]["raw"]["hr_zone_durations"] == {"aerobic": 120}
    assert "max_pace" not in rows[0]["raw"]
    assert "avg_cadence" not in rows[0]["raw"]

    assert records[1]["vo2_max"] is None
    assert rows[1]["vo2_max"] is None
    assert "hr_zone_durations" not in rows[1]["raw"]


def test_workout_extended_fields_filter_zero_and_negative_and_support_full_metrics():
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
                        '"avg_pace":417,"max_pace":-1000,"min_pace":0,'
                        '"avg_speed":-3.6,"max_speed":0,'
                        '"avg_cadence":0,"max_cadence":-1,"avg_stride":0,'
                        '"avg_stroke_freq":0,"max_stroke_freq":0,'
                        '"avg_touchdown_air_ratio":0,"min_touchdown_air_ratio":-1,'
                        '"rise_height":-1,"fall_height":0,"total_climbing":0,'
                        '"max_spo2":-1,"min_spo2":-1,'
                        '"avg_height":-20000,"max_height":0,"min_height":-154,'
                        '"train_load_level":0,"aerobic_train_effect_level":0,'
                        '"anaerobic_train_effect_level":0,"vo2_max_level":0,'
                        '"hrm_recover_rate":-1,"running_ability_index":0,'
                        '"five_kilometre_grade_prediction_duration":0,'
                        '"hrm_warm_up_duration":0,"hrm_aerobic_duration":-1}'
                    ),
                },
                {
                    "key": "swimming",
                    "category": "swimming",
                    "sid": "watch-2",
                    "time": 1750000000,
                    "watermark": 2002,
                    "value": (
                        '{"start_time":1750000000,"end_time":1750001800,"duration":1800,'
                        '"avg_stroke_freq":28,"max_stroke_freq":34,'
                        '"avg_touchdown_air_ratio":1.4,"min_touchdown_air_ratio":1.1,'
                        '"max_spo2":99,"min_spo2":96,'
                        '"avg_height":120,"max_height":180,"min_height":95,'
                        '"total_climbing":80,"aerobic_train_effect_level":3,'
                        '"anaerobic_train_effect_level":2,"vo2_max_level":4,'
                        '"running_ability_index":45,"running_ability_level":3,'
                        '"training_status":2,"training_pressure":65,'
                        '"five_kilometre_grade_prediction_duration":1500,'
                        '"ten_kilometre_grade_prediction_duration":3100,'
                        '"half_marathon_grade_prediction_duration":6900,'
                        '"full_marathon_grade_prediction_duration":14800,'
                        '"hrm_sooth_relax_duration":420,"hrm_extreme_duration":0}'
                    ),
                },
            ]
        },
    }

    records = extract_workout_records(payload)
    rows = workout_table_rows(records)

    # First record: every <= 0 extended field is strictly omitted
    for field in (
        "max_pace",
        "min_pace",
        "avg_speed",
        "max_speed",
        "avg_cadence",
        "max_cadence",
        "avg_stride",
        "avg_stroke_freq",
        "max_stroke_freq",
        "avg_touchdown_air_ratio",
        "min_touchdown_air_ratio",
        "rise_height",
        "fall_height",
        "total_climbing",
        "max_spo2",
        "min_spo2",
        "avg_altitude",
        "max_altitude",
        "min_altitude",
        "train_load_level",
        "aerobic_train_effect_level",
        "anaerobic_train_effect_level",
        "vo2_max_level",
        "hrm_recover_rate",
        "running_ability_index",
        "five_kilometre_grade_prediction_duration",
        "hr_zone_durations",
    ):
        assert records[0][field] is None
        assert field not in rows[0]["raw"]

    # Second record: every strictly > 0 extended field (including *_height aliases) is persisted
    raw2 = rows[1]["raw"]
    assert raw2["avg_stroke_freq"] == 28
    assert raw2["max_stroke_freq"] == 34
    assert raw2["avg_touchdown_air_ratio"] == 1.4
    assert raw2["min_touchdown_air_ratio"] == 1.1
    assert raw2["max_spo2"] == 99
    assert raw2["min_spo2"] == 96
    assert raw2["avg_altitude"] == 120
    assert raw2["max_altitude"] == 180
    assert raw2["min_altitude"] == 95
    assert raw2["total_climbing"] == 80
    assert raw2["aerobic_train_effect_level"] == 3
    assert raw2["anaerobic_train_effect_level"] == 2
    assert raw2["vo2_max_level"] == 4
    assert raw2["running_ability_index"] == 45
    assert raw2["running_ability_level"] == 3
    assert raw2["training_status"] == 2
    assert raw2["training_pressure"] == 65
    assert raw2["five_kilometre_grade_prediction_duration"] == 1500
    assert raw2["ten_kilometre_grade_prediction_duration"] == 3100
    assert raw2["half_marathon_grade_prediction_duration"] == 6900
    assert raw2["full_marathon_grade_prediction_duration"] == 14800
    assert raw2["hr_zone_durations"] == {"sooth_relax": 420}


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


def test_workout_base_fields_sanitize_invalid_zeros_and_reject_clock_anomalies():
    payload = {
        "code": 0,
        "result": {
            "sport_records": [
                {
                    "key": "outdoor_riding",
                    "sid": "watch",
                    "time": 1_750_000_000,
                    "watermark": 1001,
                    "value": (
                        '{"start_time":1750000000,"end_time":1750000600,"duration":600,'
                        '"distance":0,"calories":0,"total_cal":0,"steps":0,'
                        '"avg_hrm":115,"max_hrm":130,"min_hrm":0,"avg_pace":0,'
                        '"recover_time":0,"train_load":0,"train_effect":0,'
                        '"anaerobic_train_effect":0,"vitality":0}'
                    ),
                },
                {
                    "key": "walking",
                    "sid": "watch",
                    "time": 1_750_001_000,
                    "watermark": 1002,
                    "value": (
                        '{"start_time":1750001000,"end_time":1750001600,"duration":600,'
                        '"train_load":-1,"train_effect":-1,"anaerobic_train_effect":-1,"vitality":-1}'
                    ),
                },
                {
                    "key": "walking",
                    "sid": "watch",
                    "time": 978_220_800,
                    "watermark": 1003,
                    "value": '{"start_time":978220800,"end_time":978221400,"duration":600}',
                },
                {
                    "key": "walking",
                    "sid": "watch",
                    "time": 1_750_002_000,
                    "watermark": 1004,
                    "value": '{"start_time":1750002000,"end_time":1750002000,"duration":0}',
                },
            ]
        },
    }

    records = extract_workout_records(payload)
    rows = workout_table_rows(records)
    assert [row["source_record_id"] for row in rows] == ["1001", "1002"]

    first = rows[0]
    assert first["distance_m"] is None
    assert first["calories_kcal"] is None
    assert first["steps"] is None
    assert first["min_hr"] is None
    assert first["avg_hr"] == 115
    assert first["max_hr"] == 130
    assert first["raw"]["avg_pace"] is None
    assert first["raw"]["recover_time_code"] is None
    assert first["training_load"] == 0
    assert first["raw"]["train_effect"] == 0
    assert first["raw"]["anaerobic_train_effect"] == 0
    assert first["raw"]["vitality"] == 0

    second = rows[1]
    assert second["training_load"] is None
    assert second["raw"]["train_effect"] is None
    assert second["raw"]["anaerobic_train_effect"] is None
    assert second["raw"]["vitality"] is None
