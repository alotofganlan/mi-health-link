from __future__ import annotations

import base64
import hashlib
import json
import logging
import struct
import threading
import traceback
from typing import Any

from cryptography.hazmat.primitives import padding as sym_padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
import httpx
import pytest

from mi_health_link.temperature_files import (
    AES_CBC_IV,
    GEN_DOWNLOAD_URL_BATCH_SIZE,
    GEN_DOWNLOAD_URL_PATH,
    HISTORY_FITNESS_PATH,
    MAX_FEATURE_BODY_BYTES,
    TemperatureFetchError,
    build_temperature_suffix,
    decrypt_and_validate_temperature_payload,
    fetch_temperature_features,
    is_allowed_fds_url,
)
from mi_health_link.xiaomi import XiaomiResponse


def _b64u_nopad(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _encrypt_payload(
    *,
    timestamp: int,
    tz_quarters: int,
    body: bytes,
    key: bytes,
    version: int = 1,
    extra: int = 0,
    header_override: bytes | None = None,
    quote_json: bool = False,
) -> tuple[str, str]:
    header = (
        header_override
        if header_override is not None
        else struct.pack("<IbBB", timestamp, tz_quarters, version, extra)
    )
    plaintext = header + body
    padder = sym_padding.PKCS7(128).padder()
    padded = padder.update(plaintext) + padder.finalize()
    encryptor = Cipher(algorithms.AES(key), modes.CBC(AES_CBC_IV)).encryptor()
    ciphertext = encryptor.update(padded) + encryptor.finalize()
    encoded_ct = _b64u_nopad(ciphertext)
    if quote_json:
        encoded_ct = json.dumps(encoded_ct)
    return encoded_ct, _b64u_nopad(key)


class FakeXiaomiClient:
    def __init__(
        self,
        *,
        index_pages: list[XiaomiResponse | Exception] | None = None,
        download_url_handler: Any = None,
        index_error: Exception | None = None,
    ) -> None:
        self.index_pages = list(index_pages or [])
        self.download_url_handler = download_url_handler
        self.index_error = index_error
        self.calls: list[tuple[str, dict[str, Any]]] = []
        # Simulate account cookies on the Xiaomi client to prove FDS GET never uses them.
        self.cookies = {"serviceToken": "secret-service-token", "userId": "999999"}

    def encrypted_post(self, path: str, payload: dict[str, Any]) -> XiaomiResponse:
        self.calls.append((path, dict(payload)))
        if path == HISTORY_FITNESS_PATH:
            if self.index_error is not None:
                raise self.index_error
            if not self.index_pages:
                return XiaomiResponse(
                    status_code=200,
                    json_data={"code": 0, "result": {"data_list": [], "has_more": False}},
                    text="{}",
                )
            item = self.index_pages.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        if path == GEN_DOWNLOAD_URL_PATH:
            assert self.download_url_handler is not None
            return self.download_url_handler(payload)
        raise AssertionError(f"Unexpected path: {path}")


def _index_response(items: list[dict[str, Any]], *, has_more: bool = False, next_key: str = "") -> XiaomiResponse:
    return XiaomiResponse(
        status_code=200,
        json_data={
            "code": 0,
            "result": {
                "data_list": items,
                "has_more": has_more,
                "next_key": next_key,
            },
        },
        text="{}",
    )


def test_build_temperature_suffix_matches_apk_protocol() -> None:
    ts = 1_790_000_000
    sid = "watch-sid-01"
    suffix = build_temperature_suffix(timestamp=ts, sid=sid, tz_seconds=28800)

    expected_id = struct.pack("<IbB", ts, 32, 48)
    expected_sha1 = hashlib.sha1(sid.encode("utf-8")).digest()
    assert suffix == f"{_b64u_nopad(expected_id)}_{_b64u_nopad(expected_sha1)}"
    assert "=" not in suffix

    neg_suffix = build_temperature_suffix(timestamp=ts, sid=sid, tz_seconds=-18000)
    expected_neg_id = struct.pack("<IbB", ts, -20, 48)
    assert neg_suffix == f"{_b64u_nopad(expected_neg_id)}_{_b64u_nopad(expected_sha1)}"


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://cnbj1.fds.api.xiaomi.com/bucket/obj?Signature=abc", True),
        ("https://awsbj0.fds.api.xiaomi.com/path/to/file", True),
        ("https://cnbj1-fusion.fds.api.xiaomi.com:443/bucket/obj", True),
        ("http://cnbj1.fds.api.xiaomi.com/bucket/obj", False),
        ("https://fds.api.xiaomi.com/bucket/obj", False),
        ("https://evil.com/cnbj1.fds.api.xiaomi.com/obj", False),
        ("https://cnbj1.fds.api.xiaomi.com.evil.com/obj", False),
        ("https://nested.cnbj1.fds.api.xiaomi.com/obj", False),
        ("https://user:pass@cnbj1.fds.api.xiaomi.com/obj", False),
        ("https://cnbj1.fds.api.xiaomi.com:8443/obj", False),
        ("https://cnbj1.fds.api.xiaomi.com/obj#frag", False),
        ("https://cnbj1.fds.api.xiaomi.com/", False),
        ("https://cnbj1.fds.api.xiaomi.com", False),
        ("https://cnbj1.fds.api.xiaomi.com/obj\r\nX-Inject: 1", False),
        ("", False),
    ],
)
def test_is_allowed_fds_url_whitelist(url: str, expected: bool) -> None:
    assert is_allowed_fds_url(url) is expected


def test_empty_60d_window_returns_empty_list() -> None:
    as_of = 1_790_000_000
    client = FakeXiaomiClient(index_pages=[_index_response([], has_more=False)])
    assert fetch_temperature_features(client, as_of=as_of, sleep=lambda _: None) == []


def test_fetch_temperature_features_pagination_multi_sid_dedup_sort_and_bounds() -> None:
    as_of = 1_790_000_000
    lookback_start = as_of - 60 * 86400

    ts_old_out = lookback_start - 1
    ts_future = as_of + 1
    ts_1 = as_of - 30 * 86400
    ts_2 = as_of - 20 * 86400
    ts_3 = as_of - 10 * 86400

    sid_a = "sid-alpha"
    sid_b = "sid-beta"

    suf_1 = build_temperature_suffix(timestamp=ts_1, sid=sid_a, tz_seconds=28800)
    suf_2 = build_temperature_suffix(timestamp=ts_2, sid=sid_b, tz_seconds=28800)
    suf_3 = build_temperature_suffix(timestamp=ts_3, sid=sid_a, tz_seconds=32400)

    body_1 = bytes(range(13)) * 2
    body_2 = b"\x22" * (13 * 3)
    body_3 = b"\x33" * 13

    ct_1, _key_1 = _encrypt_payload(
        timestamp=ts_1, tz_quarters=32, body=body_1, key=b"0123456789abcdef", quote_json=True
    )
    ct_2, key_2 = _encrypt_payload(
        timestamp=ts_2, tz_quarters=32, body=body_2, key=b"fedcba9876543210", quote_json=False
    )
    ct_3, key_3 = _encrypt_payload(
        timestamp=ts_3, tz_quarters=36, body=body_3, key=b"abcdef0123456789", quote_json=True
    )
    padded_key_1 = base64.urlsafe_b64encode(b"0123456789abcdef").decode("ascii")

    page_1 = _index_response(
        [
            {
                "key": "temperature_characteristic",
                "sid": sid_a,
                "time": ts_3,
                "update_time": 100,
                "zone_offset": 32400,
                "value": json.dumps({"time": ts_3}),
            },
            {
                "key": "temperature_characteristic",
                "sid": "sid-stale",
                "time": ts_1,
                "update_time": 50,
                "value": json.dumps({"time": ts_1}),
            },
            {
                "key": "temperature_characteristic",
                "sid": sid_a,
                "time": ts_future,
                "update_time": 200,
                "value": json.dumps({"time": ts_future}),
            },
            {
                "key": "temperature_characteristic",
                "sid": sid_a,
                "time": ts_old_out,
                "update_time": 200,
                "value": json.dumps({"time": ts_old_out}),
            },
        ],
        has_more=True,
        next_key="cursor-2",
    )
    page_2 = _index_response(
        [
            {
                "key": "temperature_characteristic",
                "sid": sid_b,
                "time": ts_2,
                "update_time": 100,
                "value": {"time": ts_2},
            },
            {
                "key": "temperature_characteristic",
                "sid": sid_a,
                "time": ts_1,
                "update_time": 300,
                "value": json.dumps({"time": ts_1}),
            },
        ],
        has_more=False,
    )

    fds_files = {
        f"https://cnbj1.fds.api.xiaomi.com/temp/uid.{suf_1}": ct_1,
        f"https://awsbj0.fds.api.xiaomi.com/temp/uid.{suf_2}": ct_2,
        f"https://cnbj1.fds.api.xiaomi.com/temp/uid.{suf_3}": ct_3,
    }
    observed_requests: list[httpx.Request] = []

    def fds_handler(request: httpx.Request) -> httpx.Response:
        observed_requests.append(request)
        assert "cookie" not in {k.lower() for k in request.headers.keys()}
        content = fds_files[str(request.url)]
        # Even if FDS replies with Set-Cookie, subsequent requests must stay cookie-free.
        return httpx.Response(
            200,
            text=content,
            headers={"Set-Cookie": "fds_track=should_not_persist; Path=/"},
        )

    def gen_dl_handler(payload: dict[str, Any]) -> XiaomiResponse:
        assert payload["originType"] == 1
        sid = payload["sourceId"]
        if sid == sid_a:
            return XiaomiResponse(
                status_code=200,
                json_data={
                    "code": 0,
                    "result": {
                        f"{suf_1}_{ts_1}": {
                            "url": f"https://cnbj1.fds.api.xiaomi.com/temp/uid.{suf_1}",
                            "obj_key": padded_key_1,
                            "obj_name": f"uid.{suf_1}",
                        },
                        suf_3: {
                            "url": f"https://cnbj1.fds.api.xiaomi.com/temp/uid.{suf_3}",
                            "obj_key": key_3,
                            "obj_name": f"uid.{suf_3}",
                        },
                    },
                },
                text="{}",
            )
        if sid == sid_b:
            return XiaomiResponse(
                status_code=200,
                json_data={
                    "code": 0,
                    "result": [
                        {
                            "url": f"https://awsbj0.fds.api.xiaomi.com/temp/uid.{suf_2}",
                            "obj_key": key_2,
                            "obj_name": f"folder/{suf_2}",
                        }
                    ],
                },
                text="{}",
            )
        raise AssertionError(f"Unexpected sid: {sid}")

    client = FakeXiaomiClient(
        index_pages=[page_1, page_2],
        download_url_handler=gen_dl_handler,
    )
    sleeps: list[float] = []

    result = fetch_temperature_features(
        client,
        as_of=as_of,
        tz_seconds=28800,
        download_transport=httpx.MockTransport(fds_handler),
        sleep=sleeps.append,
        request_interval_seconds=0.02,
    )

    assert result == [body_1, body_2, body_3]
    index_calls = [p for path, p in client.calls if path == HISTORY_FITNESS_PATH]
    assert index_calls == [
        {
            "key": "temperature_characteristic",
            "start_time": lookback_start,
            "end_time": as_of,
        },
        {
            "key": "temperature_characteristic",
            "start_time": lookback_start,
            "end_time": as_of,
            "next_key": "cursor-2",
        },
    ]

    dl_calls = [p for path, p in client.calls if path == GEN_DOWNLOAD_URL_PATH]
    assert len(dl_calls) == 2
    assert dl_calls[0]["sourceId"] == sid_a
    assert [i["timestamp"] for i in dl_calls[0]["items"]] == [ts_1, ts_3]
    assert dl_calls[1]["sourceId"] == sid_b
    assert [i["timestamp"] for i in dl_calls[1]["items"]] == [ts_2]

    assert len(observed_requests) == 3
    assert len(sleeps) == 4
    assert all(interval == 0.02 for interval in sleeps)


def test_httpx_info_logs_do_not_leak_signed_fds_url_and_do_not_affect_other_requests(
    caplog: pytest.LogCaptureFixture,
) -> None:
    as_of = 1_790_000_000
    ts = as_of - 3600
    sid = "watch-log-audit"
    suf = build_temperature_suffix(timestamp=ts, sid=sid)
    body = b"\x42" * 13
    ct, enc_key = _encrypt_payload(
        timestamp=ts, tz_quarters=32, body=body, key=b"0123456789abcdef"
    )
    secret_ak = "SECRET_GALAXY_AK_12345"
    secret_sig = "SECRET_FDS_SIGNATURE_98765"
    signed_fds_url = (
        f"https://cnbj1.fds.api.xiaomi.com/bucket/u.{suf}"
        f"?GalaxyAccessKeyId={secret_ak}&Expires=1800000000&Signature={secret_sig}"
    )

    in_fds_request = threading.Event()
    concurrent_done = threading.Event()
    concurrent_errors: list[BaseException] = []

    def other_thread_worker() -> None:
        in_fds_request.wait(timeout=5.0)
        try:
            with httpx.Client(
                transport=httpx.MockTransport(lambda _req: httpx.Response(200, text="ok"))
            ) as other_client:
                resp = other_client.get("https://example.com/concurrent-other")
                assert resp.status_code == 200
        except BaseException as exc:
            concurrent_errors.append(exc)
        finally:
            concurrent_done.set()

    def fds_handler(_request: httpx.Request) -> httpx.Response:
        in_fds_request.set()
        assert concurrent_done.wait(timeout=5.0)
        return httpx.Response(200, text=ct)

    client = FakeXiaomiClient(
        index_pages=[
            _index_response(
                [
                    {
                        "key": "temperature_characteristic",
                        "sid": sid,
                        "time": ts,
                        "value": json.dumps({"time": ts}),
                    }
                ]
            )
        ],
        download_url_handler=lambda _payload: XiaomiResponse(
            status_code=200,
            json_data={
                "code": 0,
                "result": {
                    f"{suf}_{ts}": {
                        "url": signed_fds_url,
                        "obj_key": enc_key,
                        "obj_name": f"u.{suf}",
                    }
                },
            },
            text="{}",
        ),
    )

    with caplog.at_level(logging.INFO):
        with httpx.Client(
            transport=httpx.MockTransport(lambda _req: httpx.Response(200, text="before"))
        ) as before_client:
            before_client.get("https://example.com/public-before")

        worker = threading.Thread(target=other_thread_worker)
        worker.start()
        try:
            features = fetch_temperature_features(
                client,
                as_of=as_of,
                download_transport=httpx.MockTransport(fds_handler),
                sleep=lambda _: None,
            )
        finally:
            worker.join(timeout=5.0)

        with httpx.Client(
            transport=httpx.MockTransport(lambda _req: httpx.Response(200, text="after"))
        ) as after_client:
            after_client.get("https://example.com/public-after")

    assert not concurrent_errors
    assert features == [body]

    logged = caplog.text
    # Signed FDS URL, host, signature, and key must never appear in INFO logs.
    assert secret_ak not in logged
    assert secret_sig not in logged
    assert "fds.api.xiaomi.com" not in logged
    assert enc_key not in logged

    # Other httpx requests (before, concurrent on another thread, after) keep logging normally.
    assert "https://example.com/public-before" in logged
    assert "https://example.com/concurrent-other" in logged
    assert "https://example.com/public-after" in logged


def test_gen_download_url_batches_large_sid_by_limit() -> None:
    as_of = 1_790_000_000
    sid = "watch-batch"
    count = GEN_DOWNLOAD_URL_BATCH_SIZE + 5
    timestamps = [as_of - (count - i) * 3600 for i in range(count)]

    index_items = [
        {
            "key": "temperature_characteristic",
            "sid": sid,
            "time": ts,
            "value": json.dumps({"time": ts}),
        }
        for ts in timestamps
    ]
    key = b"1122334455667788"
    expected_bodies: list[bytes] = []
    fds_map: dict[str, str] = {}
    url_map: dict[str, dict[str, str]] = {}

    for i, ts in enumerate(timestamps):
        suf = build_temperature_suffix(timestamp=ts, sid=sid, tz_seconds=28800)
        body = bytes([i % 256]) * 13
        expected_bodies.append(body)
        ct, encoded_key = _encrypt_payload(timestamp=ts, tz_quarters=32, body=body, key=key)
        url = f"https://cnbj1.fds.api.xiaomi.com/b/u.{suf}"
        fds_map[url] = ct
        url_map[f"{suf}_{ts}"] = {
            "url": url,
            "obj_key": encoded_key,
            "obj_name": f"u.{suf}",
        }

    client = FakeXiaomiClient(
        index_pages=[_index_response(index_items)],
        download_url_handler=lambda payload: XiaomiResponse(
            status_code=200,
            json_data={
                "code": 0,
                "result": {
                    f"{it['suffix']}_{it['timestamp']}": url_map[
                        f"{it['suffix']}_{it['timestamp']}"
                    ]
                    for it in payload["items"]
                },
            },
            text="{}",
        ),
    )

    result = fetch_temperature_features(
        client,
        as_of=as_of,
        download_transport=httpx.MockTransport(
            lambda req: httpx.Response(200, text=fds_map[str(req.url)])
        ),
        sleep=lambda _: None,
    )

    assert result == expected_bodies
    dl_calls = [p for path, p in client.calls if path == GEN_DOWNLOAD_URL_PATH]
    assert [len(c["items"]) for c in dl_calls] == [GEN_DOWNLOAD_URL_BATCH_SIZE, 5]


@pytest.mark.parametrize(
    "bad_case",
    [
        "mismatched_obj_name",
        "disallowed_host",
        "http_scheme",
        "missing_descriptor",
    ],
)
def test_partial_url_rejection_raises_without_requesting_bad_url(bad_case: str) -> None:
    as_of = 1_790_000_000
    sid = "watch-sec"
    ts_ok = as_of - 7200
    ts_bad = as_of - 3600
    suf_ok = build_temperature_suffix(timestamp=ts_ok, sid=sid)
    suf_bad = build_temperature_suffix(timestamp=ts_bad, sid=sid)
    key = b"abcdefghijklmnop"
    ct_ok, enc_key = _encrypt_payload(timestamp=ts_ok, tz_quarters=32, body=b"\x5a" * 13, key=key)
    secret_sig = "SECRET_SIG_NEVER_LEAK"

    descriptors: dict[str, dict[str, str]] = {
        f"{suf_ok}_{ts_ok}": {
            "url": f"https://cnbj1.fds.api.xiaomi.com/ok/u.{suf_ok}?Signature={secret_sig}",
            "obj_key": enc_key,
            "obj_name": f"u.{suf_ok}",
        }
    }
    if bad_case == "mismatched_obj_name":
        descriptors[f"{suf_bad}_{ts_bad}"] = {
            "url": f"https://cnbj1.fds.api.xiaomi.com/bad/u.{suf_bad}?Signature={secret_sig}",
            "obj_key": enc_key,
            "obj_name": "u.wrong_suffix",
        }
    elif bad_case == "disallowed_host":
        descriptors[f"{suf_bad}_{ts_bad}"] = {
            "url": f"https://evil.example.com/bad/u.{suf_bad}?Signature={secret_sig}",
            "obj_key": enc_key,
            "obj_name": f"u.{suf_bad}",
        }
    elif bad_case == "http_scheme":
        descriptors[f"{suf_bad}_{ts_bad}"] = {
            "url": f"http://cnbj1.fds.api.xiaomi.com/bad/u.{suf_bad}?Signature={secret_sig}",
            "obj_key": enc_key,
            "obj_name": f"u.{suf_bad}",
        }
    elif bad_case == "missing_descriptor":
        pass

    requested_urls: list[str] = []

    def fds_handler(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        return httpx.Response(200, text=ct_ok)

    client = FakeXiaomiClient(
        index_pages=[
            _index_response(
                [
                    {
                        "key": "temperature_characteristic",
                        "sid": sid,
                        "time": ts_ok,
                        "value": json.dumps({"time": ts_ok}),
                    },
                    {
                        "key": "temperature_characteristic",
                        "sid": sid,
                        "time": ts_bad,
                        "value": json.dumps({"time": ts_bad}),
                    },
                ]
            )
        ],
        download_url_handler=lambda _payload: XiaomiResponse(
            status_code=200,
            json_data={"code": 0, "result": descriptors},
            text="{}",
        ),
    )

    with pytest.raises(TemperatureFetchError) as exc_info:
        fetch_temperature_features(
            client,
            as_of=as_of,
            download_transport=httpx.MockTransport(fds_handler),
            sleep=lambda _: None,
        )

    assert requested_urls == []
    assert secret_sig not in str(exc_info.value)
    assert enc_key not in str(exc_info.value)
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None


@pytest.mark.parametrize(
    "failure_mode",
    [
        "redirect",
        "http_500",
        "oversized_content_length",
        "oversized_stream",
        "timeout",
        "corrupt_payload",
    ],
)
def test_partial_fds_download_or_decrypt_failure_raises_without_leaking_secrets(
    failure_mode: str,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    as_of = 1_790_000_000
    sid = "watch-partial"
    ts_1 = as_of - 7200
    ts_2 = as_of - 3600
    suf_1 = build_temperature_suffix(timestamp=ts_1, sid=sid)
    suf_2 = build_temperature_suffix(timestamp=ts_2, sid=sid)
    key = b"abcdefghijklmnop"
    ct_1, enc_key = _encrypt_payload(timestamp=ts_1, tz_quarters=32, body=b"\x11" * 13, key=key)
    ct_2_bad_hdr, _ = _encrypt_payload(
        timestamp=ts_2 + 99, tz_quarters=32, body=b"\x22" * 13, key=key
    )
    secret_sig = "SUPER_SECRET_FDS_SIG_42"
    url_1 = f"https://cnbj1.fds.api.xiaomi.com/ok/u.{suf_1}?Signature={secret_sig}"
    url_2 = f"https://cnbj1.fds.api.xiaomi.com/fail/u.{suf_2}?Signature={secret_sig}"

    requested_paths: list[str] = []

    class ChunkedStream(httpx.SyncByteStream):
        def __iter__(self):
            yield b"A" * 300
            yield b"B" * 300

    def fds_handler(request: httpx.Request) -> httpx.Response:
        requested_paths.append(request.url.path)
        if request.url.path.startswith("/ok/"):
            return httpx.Response(200, text=ct_1)
        if failure_mode == "redirect":
            return httpx.Response(302, headers={"Location": url_1})
        if failure_mode == "http_500":
            return httpx.Response(500, text="server error")
        if failure_mode == "oversized_content_length":
            return httpx.Response(200, headers={"Content-Length": "999999"}, text="AA")
        if failure_mode == "oversized_stream":
            return httpx.Response(200, stream=ChunkedStream())
        if failure_mode == "timeout":
            raise httpx.ReadTimeout(f"timed out on {request.url}", request=request)
        if failure_mode == "corrupt_payload":
            return httpx.Response(200, text=ct_2_bad_hdr)
        raise AssertionError(failure_mode)

    client = FakeXiaomiClient(
        index_pages=[
            _index_response(
                [
                    {
                        "key": "temperature_characteristic",
                        "sid": sid,
                        "time": ts_1,
                        "value": json.dumps({"time": ts_1}),
                    },
                    {
                        "key": "temperature_characteristic",
                        "sid": sid,
                        "time": ts_2,
                        "value": json.dumps({"time": ts_2}),
                    },
                ]
            )
        ],
        download_url_handler=lambda _payload: XiaomiResponse(
            status_code=200,
            json_data={
                "code": 0,
                "result": {
                    f"{suf_1}_{ts_1}": {"url": url_1, "obj_key": enc_key, "obj_name": f"u.{suf_1}"},
                    f"{suf_2}_{ts_2}": {"url": url_2, "obj_key": enc_key, "obj_name": f"u.{suf_2}"},
                },
            },
            text="{}",
        ),
    )

    tb_text = ""
    with caplog.at_level(logging.INFO):
        try:
            fetch_temperature_features(
                client,
                as_of=as_of,
                download_transport=httpx.MockTransport(fds_handler),
                sleep=lambda _: None,
                max_download_bytes=512,
            )
        except TemperatureFetchError as exc:
            assert exc.__cause__ is None
            assert exc.__context__ is None
            tb_text = traceback.format_exc()
        else:
            pytest.fail(f"Expected TemperatureFetchError for {failure_mode}")

    # Must not follow redirects (only 2 requests: /ok and /fail).
    assert requested_paths == [f"/ok/u.{suf_1}", f"/fail/u.{suf_2}"]

    captured = capsys.readouterr()
    for channel in (tb_text, caplog.text, captured.out, captured.err):
        assert secret_sig not in channel
        assert "fds.api.xiaomi.com" not in channel
        assert enc_key not in channel


def test_partial_index_pagination_and_partial_sid_batch_failure_raise() -> None:
    as_of = 1_790_000_000
    ts_1 = as_of - 7200
    ts_2 = as_of - 3600

    # Page 1 succeeds with 1 item, page 2 returns HTTP 500 -> must NOT return partial page 1.
    partial_page_client = FakeXiaomiClient(
        index_pages=[
            _index_response(
                [
                    {
                        "key": "temperature_characteristic",
                        "sid": "sid-1",
                        "time": ts_1,
                        "value": json.dumps({"time": ts_1}),
                    }
                ],
                has_more=True,
                next_key="cursor-2",
            ),
            XiaomiResponse(status_code=500, json_data=None, text="error"),
        ]
    )
    with pytest.raises(TemperatureFetchError):
        fetch_temperature_features(partial_page_client, as_of=as_of, sleep=lambda _: None)

    # Index transport error raises safely without chaining raw exception.
    err_client = FakeXiaomiClient(
        index_error=httpx.ConnectError("connect failed to secret-endpoint")
    )
    with pytest.raises(TemperatureFetchError) as err_exc:
        fetch_temperature_features(err_client, as_of=as_of, sleep=lambda _: None)
    assert "secret-endpoint" not in str(err_exc.value)
    assert err_exc.value.__cause__ is None
    assert err_exc.value.__context__ is None

    # Cursor loop raises TemperatureFetchError cleanly without infinite loop.
    loop_client = FakeXiaomiClient(
        index_pages=[
            _index_response(
                [
                    {
                        "key": "temperature_characteristic",
                        "sid": "sid-1",
                        "time": ts_1,
                        "value": json.dumps({"time": ts_1}),
                    }
                ],
                has_more=True,
                next_key="stuck-cursor",
            ),
            _index_response([], has_more=True, next_key="stuck-cursor"),
        ]
    )
    with pytest.raises(TemperatureFetchError):
        fetch_temperature_features(loop_client, as_of=as_of, sleep=lambda _: None)
    assert sum(1 for path, _ in loop_client.calls if path == HISTORY_FITNESS_PATH) == 2

    # has_more=True with missing next_key raises.
    missing_cursor_client = FakeXiaomiClient(
        index_pages=[_index_response([], has_more=True, next_key="")]
    )
    with pytest.raises(TemperatureFetchError):
        fetch_temperature_features(missing_cursor_client, as_of=as_of, sleep=lambda _: None)

    # Malformed temperature_characteristic index item raises instead of silently dropping.
    malformed_item_client = FakeXiaomiClient(
        index_pages=[
            _index_response(
                [
                    {
                        "key": "temperature_characteristic",
                        "sid": "sid-1",
                        "value": "{not-json",
                    }
                ]
            )
        ]
    )
    with pytest.raises(TemperatureFetchError):
        fetch_temperature_features(malformed_item_client, as_of=as_of, sleep=lambda _: None)

    # Multi-sid: sid_a genDownloadUrl succeeds, sid_b fails -> must raise, not return only sid_a.
    suf_1 = build_temperature_suffix(timestamp=ts_1, sid="sid-a")
    _ct_1, key_1 = _encrypt_payload(
        timestamp=ts_1, tz_quarters=32, body=b"\x11" * 13, key=b"0123456789abcdef"
    )

    def partial_sid_dl(payload: dict[str, Any]) -> XiaomiResponse:
        if payload["sourceId"] == "sid-a":
            return XiaomiResponse(
                status_code=200,
                json_data={
                    "code": 0,
                    "result": {
                        suf_1: {
                            "url": f"https://cnbj1.fds.api.xiaomi.com/ok/u.{suf_1}",
                            "obj_key": key_1,
                            "obj_name": f"u.{suf_1}",
                        }
                    },
                },
                text="{}",
            )
        return XiaomiResponse(status_code=502, json_data=None, text="bad gateway")

    partial_sid_client = FakeXiaomiClient(
        index_pages=[
            _index_response(
                [
                    {
                        "key": "temperature_characteristic",
                        "sid": "sid-a",
                        "time": ts_1,
                        "value": json.dumps({"time": ts_1}),
                    },
                    {
                        "key": "temperature_characteristic",
                        "sid": "sid-b",
                        "time": ts_2,
                        "value": json.dumps({"time": ts_2}),
                    },
                ]
            )
        ],
        download_url_handler=partial_sid_dl,
    )
    with pytest.raises(TemperatureFetchError):
        fetch_temperature_features(partial_sid_client, as_of=as_of, sleep=lambda _: None)


def test_decrypt_and_validate_header_and_body_constraints() -> None:
    ts = 1_790_000_123
    tz_q = 32
    key = b"0123456789abcdef"

    for size in (13, 1274, MAX_FEATURE_BODY_BYTES):
        body = b"\x07" * size
        ct, enc_key = _encrypt_payload(timestamp=ts, tz_quarters=tz_q, body=body, key=key)
        assert (
            decrypt_and_validate_temperature_payload(
                encoded_ciphertext=ct,
                encoded_key=enc_key,
                expected_timestamp=ts,
                expected_tz_quarters=tz_q,
            )
            == body
        )

    for kwargs in (
        {"timestamp": ts + 1, "tz_quarters": tz_q, "body": b"A" * 13},
        {"timestamp": ts, "tz_quarters": 36, "body": b"A" * 13},
        {"timestamp": ts, "tz_quarters": tz_q, "body": b"A" * 13, "version": 2},
        {"timestamp": ts, "tz_quarters": tz_q, "body": b"A" * 13, "extra": 1},
        {
            "timestamp": ts,
            "tz_quarters": tz_q,
            "body": b"A" * 13,
            "header_override": struct.pack("<IbB", ts, tz_q, 48),
        },
        {"timestamp": ts, "tz_quarters": tz_q, "body": b""},
        {"timestamp": ts, "tz_quarters": tz_q, "body": b"A" * 14},
        {"timestamp": ts, "tz_quarters": tz_q, "body": b"A" * (MAX_FEATURE_BODY_BYTES + 13)},
    ):
        ct, enc_key = _encrypt_payload(key=key, **kwargs)
        assert (
            decrypt_and_validate_temperature_payload(
                encoded_ciphertext=ct,
                encoded_key=enc_key,
                expected_timestamp=ts,
                expected_tz_quarters=tz_q,
            )
            is None
        )

    assert (
        decrypt_and_validate_temperature_payload(
            encoded_ciphertext="not!valid!b64",
            encoded_key=_b64u_nopad(key),
            expected_timestamp=ts,
            expected_tz_quarters=tz_q,
        )
        is None
    )
    assert (
        decrypt_and_validate_temperature_payload(
            encoded_ciphertext=ct,
            encoded_key=_b64u_nopad(b"short"),
            expected_timestamp=ts,
            expected_tz_quarters=tz_q,
        )
        is None
    )


def test_argument_validation() -> None:
    client = FakeXiaomiClient()
    with pytest.raises(ValueError):
        fetch_temperature_features(client, as_of=0)
    with pytest.raises(ValueError):
        fetch_temperature_features(client, as_of=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        fetch_temperature_features(client, as_of=10_000_000_000)
    with pytest.raises(ValueError):
        fetch_temperature_features(client, as_of=1_790_000_000, tz_seconds=200_000)
