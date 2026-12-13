from __future__ import annotations

import base64
from collections import defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import hashlib
import json
import logging
import re
import struct
import threading
import time
from typing import Any, Callable, Iterator, Protocol
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import padding as sym_padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
import httpx

from .xiaomi import XiaomiResponse

TEMPERATURE_CHARACTERISTIC_KEY = "temperature_characteristic"
HISTORY_FITNESS_PATH = "/app/v1/data/get_fitness_data_by_time"
GEN_DOWNLOAD_URL_PATH = "/healthkit/v1/sportDetail/genDownloadUrl"
GEN_DOWNLOAD_URL_ORIGIN_TYPE = 1

TEMPERATURE_SUFFIX_TYPE = 48
TEMPERATURE_HEADER_VERSION = 1
TEMPERATURE_HEADER_EXTRA = 0
TEMPERATURE_HEADER_SIZE = 7
AES_CBC_IV = b"1234567887654321"
FEATURE_RECORD_SIZE = 13
MAX_FEATURE_BODY_BYTES = 5304

DEFAULT_LOOKBACK_DAYS = 60
SECONDS_PER_DAY = 24 * 60 * 60
MAX_UINT32 = 0xFFFFFFFF

GEN_DOWNLOAD_URL_BATCH_SIZE = 20
MAX_INDEX_PAGES = 50
MAX_TEMPERATURE_FILES = 500
MAX_DOWNLOAD_BYTES = 32 * 1024
DEFAULT_DOWNLOAD_TIMEOUT_SECONDS = 15.0
DEFAULT_REQUEST_INTERVAL_SECONDS = 0.05

ALLOWED_FDS_HOST_SUFFIX = ".fds.api.xiaomi.com"
_SINGLE_DNS_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_B64URL_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_VALID_AES_KEY_LENGTHS = (16, 24, 32)

_SUPPRESS_FDS_HTTP_LOGS: ContextVar[bool] = ContextVar(
    "_temperature_files_suppress_fds_http_logs",
    default=False,
)
_HTTPX_SENSITIVE_LOGGER_NAMES = (
    "httpx",
    "httpcore",
    "httpcore.connection",
    "httpcore.http11",
    "httpcore.http2",
    "httpcore.proxy",
    "httpcore.socks",
)
_LOG_FILTER_LOCK = threading.Lock()


class _ScopedFdsLogFilter(logging.Filter):
    """Drop httpx/httpcore log records only in contexts actively downloading FDS URLs."""

    def filter(self, record: logging.LogRecord) -> bool:
        return not _SUPPRESS_FDS_HTTP_LOGS.get()


_FDS_LOG_FILTER = _ScopedFdsLogFilter()


def _ensure_fds_log_filters() -> None:
    with _LOG_FILTER_LOCK:
        for logger_name in _HTTPX_SENSITIVE_LOGGER_NAMES:
            logger = logging.getLogger(logger_name)
            if _FDS_LOG_FILTER not in logger.filters:
                logger.addFilter(_FDS_LOG_FILTER)


@contextmanager
def _suppress_fds_http_logs() -> Iterator[None]:
    """Suppress httpx/httpcore logging strictly for the current FDS request context."""
    _ensure_fds_log_filters()
    token = _SUPPRESS_FDS_HTTP_LOGS.set(True)
    try:
        yield
    finally:
        _SUPPRESS_FDS_HTTP_LOGS.reset(token)


class TemperatureFetchError(RuntimeError):
    """Raised when temperature feature indexing, download, or validation fails."""


class XiaomiClientLike(Protocol):
    def encrypted_post(self, path: str, payload: dict[str, Any]) -> XiaomiResponse: ...


@dataclass(frozen=True)
class TemperatureIndexEntry:
    sid: str
    timestamp: int
    tz_quarters: int
    suffix: str
    update_time: int = 0


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _encode_b64url_nopad(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_b64url(text: str, *, allow_json_quotes: bool = False) -> bytes:
    if not isinstance(text, str):
        raise ValueError("base64url input must be str")
    cleaned = text.strip()
    if (
        allow_json_quotes
        and len(cleaned) >= 2
        and cleaned[0] == '"'
        and cleaned[-1] == '"'
    ):
        parsed = json.loads(cleaned)
        if not isinstance(parsed, str):
            raise ValueError("invalid quoted base64url payload")
        cleaned = parsed.strip()
    if not cleaned:
        raise ValueError("empty base64url input")

    stripped = cleaned.rstrip("=")
    pad_count = len(cleaned) - len(stripped)
    if pad_count > 2 or not stripped or not _B64URL_RE.fullmatch(stripped):
        raise ValueError("invalid base64url characters")
    rem = len(stripped) % 4
    if rem == 1:
        raise ValueError("invalid base64url length")
    expected_pad = (4 - rem) % 4
    if pad_count not in (0, expected_pad):
        raise ValueError("invalid base64url padding")
    padded = stripped + ("=" * expected_pad)
    return base64.urlsafe_b64decode(padded.encode("ascii"))


def _tz_seconds_to_quarters(tz_seconds: int) -> int:
    if not _is_strict_int(tz_seconds):
        raise ValueError("tz_seconds must be an integer")
    tz_quarters = tz_seconds // 900
    if tz_quarters < -128 or tz_quarters > 127:
        raise ValueError("tz_seconds out of signed quarter-hour range")
    return tz_quarters


def build_temperature_suffix(
    *,
    timestamp: int,
    sid: str,
    tz_seconds: int = 28800,
) -> str:
    """Build APK 3.62.0 temperature feature suffix: b64url(ID)_b64url(sha1(sid))."""
    if not _is_strict_int(timestamp) or timestamp < 0 or timestamp > MAX_UINT32:
        raise ValueError("timestamp must be a uint32 Unix second")
    if not isinstance(sid, str) or not sid:
        raise ValueError("sid must be a non-empty string")
    tz_quarters = _tz_seconds_to_quarters(tz_seconds)
    file_id = struct.pack("<IbB", timestamp, tz_quarters, TEMPERATURE_SUFFIX_TYPE)
    sid_digest = hashlib.sha1(sid.encode("utf-8")).digest()
    return f"{_encode_b64url_nopad(file_id)}_{_encode_b64url_nopad(sid_digest)}"


def is_allowed_fds_url(url: str) -> bool:
    """Allow only HTTPS URLs on official single-label *.fds.api.xiaomi.com hosts."""
    if not isinstance(url, str) or not url:
        return False
    if any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in url):
        return False
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        return False

    if parsed.scheme.lower() != "https":
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    if port not in (None, 443):
        return False
    if parsed.fragment:
        return False
    if not parsed.path or parsed.path == "/":
        return False

    hostname = (parsed.hostname or "").lower()
    if not hostname or not hostname.isascii() or hostname.endswith("."):
        return False
    if not hostname.endswith(ALLOWED_FDS_HOST_SUFFIX):
        return False

    subdomain = hostname[: -len(ALLOWED_FDS_HOST_SUFFIX)]
    return bool(_SINGLE_DNS_LABEL_RE.fullmatch(subdomain))


def _obj_name_matches_suffix(obj_name: Any, suffix: str) -> bool:
    if not isinstance(obj_name, str) or not obj_name or not suffix:
        return False
    if obj_name == suffix:
        return True
    return any(obj_name.endswith(f"{sep}{suffix}") for sep in (".", "/", "_"))


def decrypt_and_validate_temperature_payload(
    *,
    encoded_ciphertext: str,
    encoded_key: str,
    expected_timestamp: int,
    expected_tz_quarters: int,
) -> bytes | None:
    """Decrypt FDS ciphertext and validate its 7-byte header and 13-byte-aligned body."""
    try:
        key_bytes = _decode_b64url(encoded_key, allow_json_quotes=False)
        if len(key_bytes) not in _VALID_AES_KEY_LENGTHS:
            return None

        ciphertext = _decode_b64url(encoded_ciphertext, allow_json_quotes=True)
        if not ciphertext or len(ciphertext) % 16 != 0:
            return None

        decryptor = Cipher(
            algorithms.AES(key_bytes),
            modes.CBC(AES_CBC_IV),
        ).decryptor()
        padded_plaintext = decryptor.update(ciphertext) + decryptor.finalize()

        unpadder = sym_padding.PKCS7(128).unpadder()
        plaintext = unpadder.update(padded_plaintext) + unpadder.finalize()
    except Exception:
        return None

    if len(plaintext) <= TEMPERATURE_HEADER_SIZE:
        return None

    ts_hdr, tz_hdr, version_hdr, extra_hdr = struct.unpack(
        "<IbBB",
        plaintext[:TEMPERATURE_HEADER_SIZE],
    )
    if (
        ts_hdr != expected_timestamp
        or tz_hdr != expected_tz_quarters
        or version_hdr != TEMPERATURE_HEADER_VERSION
        or extra_hdr != TEMPERATURE_HEADER_EXTRA
    ):
        return None

    body = plaintext[TEMPERATURE_HEADER_SIZE:]
    if not (0 < len(body) <= MAX_FEATURE_BODY_BYTES):
        return None
    if len(body) % FEATURE_RECORD_SIZE != 0:
        return None
    return body


def _safe_encrypted_post(
    client: XiaomiClientLike,
    path: str,
    payload: dict[str, Any],
) -> XiaomiResponse | None:
    try:
        return client.encrypted_post(path, payload)
    except Exception:
        return None


def _response_result_dict(response: XiaomiResponse) -> dict[str, Any] | None:
    if not (200 <= response.status_code < 300):
        return None
    data = response.json_data
    if not isinstance(data, dict):
        return None
    if data.get("code") not in (None, 0):
        return None
    result = data.get("result")
    return result if isinstance(result, dict) else None


def _response_result_any(response: XiaomiResponse) -> Any | None:
    if not (200 <= response.status_code < 300):
        return None
    data = response.json_data
    if not isinstance(data, dict):
        return None
    if data.get("code") not in (None, 0):
        return None
    return data.get("result")


def _parse_index_entry(
    item: Any,
    *,
    start_time: int,
    end_time: int,
    default_tz_seconds: int,
) -> tuple[str, TemperatureIndexEntry | None]:
    """Return ('ok', entry), ('ignore', None), or ('invalid', None)."""
    if not isinstance(item, dict):
        return ("invalid", None)

    key = item.get("key")
    if key is not None and str(key) != TEMPERATURE_CHARACTERISTIC_KEY:
        return ("ignore", None)

    raw_sid = item.get("sid")
    if not isinstance(raw_sid, str):
        return ("invalid", None)
    sid = raw_sid.strip()
    if not sid:
        return ("invalid", None)

    raw_value = item.get("value")
    if isinstance(raw_value, str):
        try:
            parsed_value = json.loads(raw_value)
        except json.JSONDecodeError:
            return ("invalid", None)
    elif isinstance(raw_value, dict):
        parsed_value = raw_value
    else:
        return ("invalid", None)

    if not isinstance(parsed_value, dict):
        return ("invalid", None)

    ts = parsed_value.get("time")
    if not _is_strict_int(ts) or ts < 0 or ts > MAX_UINT32:
        return ("invalid", None)
    if ts < start_time or ts > end_time:
        return ("ignore", None)

    raw_zone_offset = item.get("zone_offset")
    if _is_strict_int(raw_zone_offset) and -128 <= (raw_zone_offset // 900) <= 127:
        record_tz_seconds = raw_zone_offset
    else:
        record_tz_seconds = default_tz_seconds

    tz_quarters = record_tz_seconds // 900
    suffix = build_temperature_suffix(
        timestamp=ts,
        sid=sid,
        tz_seconds=record_tz_seconds,
    )

    raw_update_time = item.get("update_time")
    update_time = raw_update_time if _is_strict_int(raw_update_time) else 0

    return (
        "ok",
        TemperatureIndexEntry(
            sid=sid,
            timestamp=ts,
            tz_quarters=tz_quarters,
            suffix=suffix,
            update_time=update_time,
        ),
    )


def _fetch_index_entries(
    client: XiaomiClientLike,
    *,
    start_time: int,
    end_time: int,
    default_tz_seconds: int,
    max_pages: int = MAX_INDEX_PAGES,
) -> list[TemperatureIndexEntry]:
    by_timestamp: dict[int, TemperatureIndexEntry] = {}
    next_key: str | None = None
    seen_cursors: set[str] = set()

    for _ in range(max_pages):
        payload: dict[str, Any] = {
            "key": TEMPERATURE_CHARACTERISTIC_KEY,
            "start_time": start_time,
            "end_time": end_time,
        }
        if next_key is not None:
            payload["next_key"] = next_key

        response = _safe_encrypted_post(client, HISTORY_FITNESS_PATH, payload)
        if response is None:
            raise TemperatureFetchError("temperature index request failed")

        result = _response_result_dict(response)
        if result is None:
            raise TemperatureFetchError("temperature index response invalid")

        data_list = result.get("data_list")
        if data_list is not None and not isinstance(data_list, list):
            raise TemperatureFetchError("temperature index data_list invalid")
        if isinstance(data_list, list):
            for raw_item in data_list:
                status, entry = _parse_index_entry(
                    raw_item,
                    start_time=start_time,
                    end_time=end_time,
                    default_tz_seconds=default_tz_seconds,
                )
                if status == "invalid":
                    raise TemperatureFetchError("temperature index item malformed")
                if entry is None:
                    continue
                existing = by_timestamp.get(entry.timestamp)
                if existing is None or (
                    entry.update_time,
                    entry.sid,
                    entry.suffix,
                ) > (
                    existing.update_time,
                    existing.sid,
                    existing.suffix,
                ):
                    by_timestamp[entry.timestamp] = entry

        has_more = bool(result.get("has_more"))
        if not has_more:
            ordered = [by_timestamp[ts] for ts in sorted(by_timestamp)]
            if len(ordered) > MAX_TEMPERATURE_FILES:
                raise TemperatureFetchError("temperature index exceeded file limit")
            return ordered

        raw_next_key = result.get("next_key")
        if not raw_next_key:
            raise TemperatureFetchError("temperature index pagination missing next_key")
        candidate = str(raw_next_key)
        if candidate in seen_cursors:
            raise TemperatureFetchError("temperature index pagination cursor loop")
        seen_cursors.add(candidate)
        next_key = candidate

    raise TemperatureFetchError("temperature index exceeded page limit")


def _extract_descriptor_fields(
    candidate: Any,
    *,
    expected_suffix: str,
) -> tuple[str, str] | None:
    if not isinstance(candidate, dict):
        return None
    if "suffix" in candidate and candidate.get("suffix") != expected_suffix:
        return None
    if not _obj_name_matches_suffix(candidate.get("obj_name"), expected_suffix):
        return None

    url = candidate.get("url")
    obj_key = candidate.get("obj_key")
    if not isinstance(url, str) or not isinstance(obj_key, str) or not obj_key.strip():
        return None
    if not is_allowed_fds_url(url):
        return None
    return url, obj_key


def _match_download_descriptor(
    result: Any,
    entry: TemperatureIndexEntry,
) -> tuple[str, str] | None:
    if isinstance(result, dict):
        direct_keys = (entry.suffix, f"{entry.suffix}_{entry.timestamp}")
        matched_entries = [
            result[key]
            for key in direct_keys
            if key in result and isinstance(result[key], dict)
        ]
        if matched_entries:
            if len(matched_entries) > 1 and matched_entries[0] != matched_entries[1]:
                return None
            return _extract_descriptor_fields(
                matched_entries[0],
                expected_suffix=entry.suffix,
            )

        for list_field in ("items", "list", "data_list"):
            nested = result.get(list_field)
            if isinstance(nested, list):
                return _match_download_descriptor(nested, entry)
        return None

    if isinstance(result, list):
        matches: list[tuple[str, str]] = []
        for item in result:
            extracted = _extract_descriptor_fields(
                item,
                expected_suffix=entry.suffix,
            )
            if extracted is not None:
                matches.append(extracted)
        if len(matches) == 1:
            return matches[0]
        return None

    return None


class _RateLimiter:
    def __init__(
        self,
        interval_seconds: float,
        sleep_fn: Callable[[float], None],
    ) -> None:
        self._interval = max(0.0, float(interval_seconds))
        self._sleep = sleep_fn
        self._has_called = False

    def wait(self) -> None:
        if self._has_called and self._interval > 0.0:
            self._sleep(self._interval)
        self._has_called = True


def _download_ciphertext_text(
    download_client: httpx.Client,
    url: str,
    *,
    max_bytes: int,
) -> str | None:
    try:
        download_client.cookies.clear()
        with _suppress_fds_http_logs():
            with download_client.stream("GET", url) as response:
                if response.status_code != 200:
                    return None
                content_length = response.headers.get("content-length")
                if content_length is not None:
                    try:
                        declared_len = int(content_length)
                    except ValueError:
                        return None
                    if declared_len < 0 or declared_len > max_bytes:
                        return None

                buf = bytearray()
                for chunk in response.iter_bytes():
                    if not chunk:
                        continue
                    if len(buf) + len(chunk) > max_bytes:
                        return None
                    buf.extend(chunk)
    except Exception:
        return None
    finally:
        download_client.cookies.clear()

    try:
        return buf.decode("ascii")
    except UnicodeDecodeError:
        return None


def fetch_temperature_features(
    client: XiaomiClientLike,
    *,
    as_of: int,
    tz_seconds: int = 28800,
    lookback_days: int = DEFAULT_LOOKBACK_DAYS,
    download_transport: httpx.BaseTransport | None = None,
    sleep: Callable[[float], None] | None = None,
    request_interval_seconds: float = DEFAULT_REQUEST_INTERVAL_SECONDS,
    download_timeout_seconds: float = DEFAULT_DOWNLOAD_TIMEOUT_SECONDS,
    max_download_bytes: int = MAX_DOWNLOAD_BYTES,
) -> list[bytes]:
    """Fetch, verify, and decrypt 60-day temperature feature blobs up to ``as_of``.

    Raises ``TemperatureFetchError`` with secret-free messages on any partial or
    complete failure so incomplete feature sets are never silently treated as complete.
    """
    if not _is_strict_int(as_of) or as_of <= 0 or as_of > MAX_UINT32:
        raise ValueError("as_of must be a positive uint32 Unix timestamp in seconds")
    _tz_seconds_to_quarters(tz_seconds)
    if not _is_strict_int(lookback_days) or lookback_days <= 0:
        raise ValueError("lookback_days must be a positive integer")
    if download_timeout_seconds <= 0:
        raise ValueError("download_timeout_seconds must be positive")
    if not _is_strict_int(max_download_bytes) or max_download_bytes <= 0:
        raise ValueError("max_download_bytes must be a positive integer")

    start_time = max(0, as_of - lookback_days * SECONDS_PER_DAY)
    entries = _fetch_index_entries(
        client,
        start_time=start_time,
        end_time=as_of,
        default_tz_seconds=tz_seconds,
    )
    if not entries:
        return []

    limiter = _RateLimiter(
        request_interval_seconds,
        sleep or time.sleep,
    )

    entries_by_sid: dict[str, list[TemperatureIndexEntry]] = defaultdict(list)
    for entry in entries:
        entries_by_sid[entry.sid].append(entry)

    descriptors_by_ts: dict[int, tuple[TemperatureIndexEntry, str, str]] = {}
    for sid in sorted(entries_by_sid):
        sid_entries = entries_by_sid[sid]
        for offset in range(0, len(sid_entries), GEN_DOWNLOAD_URL_BATCH_SIZE):
            batch = sid_entries[offset : offset + GEN_DOWNLOAD_URL_BATCH_SIZE]
            limiter.wait()
            payload = {
                "sourceId": sid,
                "items": [
                    {"timestamp": item.timestamp, "suffix": item.suffix}
                    for item in batch
                ],
                "originType": GEN_DOWNLOAD_URL_ORIGIN_TYPE,
            }
            response = _safe_encrypted_post(client, GEN_DOWNLOAD_URL_PATH, payload)
            if response is None:
                raise TemperatureFetchError("temperature download URL request failed")

            result = _response_result_any(response)
            if result is None:
                raise TemperatureFetchError("temperature download URL response invalid")

            for item in batch:
                matched = _match_download_descriptor(result, item)
                if matched is None:
                    raise TemperatureFetchError(
                        "temperature download URL missing or rejected"
                    )
                url, obj_key = matched
                descriptors_by_ts[item.timestamp] = (item, url, obj_key)

    if len(descriptors_by_ts) != len(entries):
        raise TemperatureFetchError("temperature download URL set incomplete")

    timeout = httpx.Timeout(
        download_timeout_seconds,
        connect=min(5.0, float(download_timeout_seconds)),
    )
    features: list[bytes] = []
    with httpx.Client(
        timeout=timeout,
        follow_redirects=False,
        cookies={},
        headers={"Accept": "*/*"},
        transport=download_transport,
    ) as download_client:
        for ts in sorted(descriptors_by_ts):
            entry, url, obj_key = descriptors_by_ts[ts]
            limiter.wait()
            ciphertext_text = _download_ciphertext_text(
                download_client,
                url,
                max_bytes=max_download_bytes,
            )
            if ciphertext_text is None:
                raise TemperatureFetchError("temperature feature download failed")
            body = decrypt_and_validate_temperature_payload(
                encoded_ciphertext=ciphertext_text,
                encoded_key=obj_key,
                expected_timestamp=entry.timestamp,
                expected_tz_quarters=entry.tz_quarters,
            )
            if body is None:
                raise TemperatureFetchError(
                    "temperature feature payload validation failed"
                )
            features.append(body)

    if len(features) != len(entries):
        raise TemperatureFetchError("temperature feature fetch incomplete")
    return features
