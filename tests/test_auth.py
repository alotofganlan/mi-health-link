import base64
import hashlib
import json

import httpx
import pytest

from mi_health_link.auth import (
    XiaomiLoginError,
    append_query,
    login_qr,
    make_client_sign,
    parse_xiaomi_json,
)


def test_parse_xiaomi_prefixed_json():
    assert parse_xiaomi_json('&&&START&&&{"code":0}') == {"code": 0}


def test_client_sign_matches_sha1_definition():
    expected = base64.b64encode(
        hashlib.sha1(b"nonce=123&abc").digest()
    ).decode("ascii")
    assert make_client_sign(123, "abc") == expected


def test_append_query_preserves_existing_query():
    url = append_query("https://example.test/sts?a=1", clientSign="xyz")
    assert "a=1" in url
    assert "clientSign=xyz" in url


def test_login_qr_polls_and_exchanges_pass_token_for_miothealth_session(tmp_path):
    poll_count = 0
    qr_events: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal poll_count
        url = str(request.url)
        if request.url.path == "/longPolling/loginUrl":
            return httpx.Response(
                200,
                text='&&&START&&&' + json.dumps({
                    "code": 0,
                    "qr": "https://account.xiaomi.com/longPolling/qr?ticket=t1",
                    "loginUrl": "https://account.xiaomi.com/longPolling/login?ticket=t1",
                    "lp": "https://lp.account.xiaomi.com/longPolling/login?ticket=t1",
                    "timeout": 120,
                }),
            )
        if request.url.host == "lp.account.xiaomi.com":
            poll_count += 1
            if poll_count == 1:
                return httpx.Response(200, text='&&&START&&&{"code":5003}')
            return httpx.Response(
                200,
                text='&&&START&&&' + json.dumps({
                    "code": 0,
                    "userId": 123456,
                    "passToken": "qr-pass-token",
                }),
            )
        if request.url.path == "/pass/serviceLogin":
            return httpx.Response(
                200,
                text='&&&START&&&' + json.dumps({
                    "code": 0,
                    "userId": 123456,
                    "cUserId": "c-user-1",
                    "ssecurity": "ssec-1",
                    "nonce": 999,
                    "location": "https://sts-hlth.io.mi.com/healthapp/sts?d=1",
                }),
            )
        if url.startswith("https://sts-hlth.io.mi.com/healthapp/sts"):
            return httpx.Response(
                200,
                text="ok",
                headers={"Set-Cookie": "serviceToken=svc-tok-1; Path=/"},
            )
        raise AssertionError(f"Unexpected URL {url}")

    output = tmp_path / "xiaomi-credentials.json"
    creds = login_qr(
        region="cn",
        output=output,
        timeout_seconds=60,
        poll_interval_seconds=0.0,
        on_qr=qr_events.append,
        transport=httpx.MockTransport(handler),
        sleep_fn=lambda _s: None,
    )

    assert len(qr_events) == 1
    assert qr_events[0]["login_url"] == "https://account.xiaomi.com/longPolling/login?ticket=t1"
    assert qr_events[0]["terminal_qr"] and len(qr_events[0]["terminal_qr"]) > 20
    assert creds.user_id == "123456"
    assert creds.c_user_id == "c-user-1"
    assert creds.service_token == "svc-tok-1"
    assert creds.pass_token == "qr-pass-token"
    assert json.loads(output.read_text(encoding="utf-8"))["service_token"] == "svc-tok-1"


def test_login_qr_rejects_non_xiaomi_polling_url(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text='&&&START&&&' + json.dumps({
                "code": 0,
                "lp": "https://evil.example.com/steal",
                "loginUrl": "https://account.xiaomi.com/ok",
            }),
        )

    with pytest.raises(XiaomiLoginError, match="non-Xiaomi"):
        login_qr(
            region="cn",
            output=tmp_path / "creds.json",
            transport=httpx.MockTransport(handler),
        )
