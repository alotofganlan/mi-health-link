from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import time

import httpx

from .auth import XiaomiLoginError, import_credentials, login_interactive, login_qr
from .auto_discovery import AutoDiscoveryRunner, DiscoveryError
from .config import load_credentials, load_settings
from .device_capabilities import (
    evaluate_hardware_capability_exclusions,
    format_device_capability_guidance,
)
from .migrate_postgres import (
    build_parser as build_migrate_parser,
    run as run_migrate_postgres,
)
from .postgres_schema import init_postgres_schema
from .presets import load_presets
from .special_discovery import SpecialProbe, default_special_probes, run_special_probes
from .storage import build_sync_store, resolve_storage_backend
from .sync_store import DirectSupabaseStore
from .xiaomi import XiaomiHealthClient


def _store_from_settings(settings):
    return build_sync_store(settings, supabase_cls=DirectSupabaseStore)


def _print_post_login_device_guidance(settings, creds) -> None:
    try:
        with XiaomiHealthClient(settings, creds) as client:
            decision = evaluate_hardware_capability_exclusions(client=client)
    except Exception:
        return
    apk_configured = bool((os.getenv("MI_HEALTH_MENSTRUAL_APK") or "").strip())
    for line in format_device_capability_guidance(decision, apk_configured=apk_configured):
        print(line)


def cmd_login(args: argparse.Namespace) -> int:
    settings = load_settings()
    region = args.region or settings.region
    use_password = bool(getattr(args, "password", False) or args.username)
    try:
        if use_password:
            creds = login_interactive(
                username=args.username,
                password=None,
                region=region,
                sid=args.sid,
                output=settings.credentials_file,
            )
        else:
            creds = login_qr(
                region=region,
                output=settings.credentials_file,
                timeout_seconds=int(getattr(args, "timeout", 300) or 300),
            )
    except (XiaomiLoginError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(f"Saved Xiaomi session to {settings.credentials_file}")
    print("Keep this file private; do not upload or paste it into chat.")
    if not getattr(args, "skip_device_check", False):
        _print_post_login_device_guidance(settings, creds)
    return 0


def cmd_devices(args: argparse.Namespace) -> int:
    settings = load_settings()
    creds = load_credentials(settings.credentials_file, settings.region)
    with XiaomiHealthClient(settings, creds) as client:
        decision = evaluate_hardware_capability_exclusions(client=client)
    apk_configured = bool((os.getenv("MI_HEALTH_MENSTRUAL_APK") or "").strip())
    payload = {
        "status": decision.reason,
        "bound_models": list(decision.bound_models),
        "active_features": sorted(decision.active_features),
        "excluded_hardware_metrics": sorted(decision.excluded_keys),
        "supports_skin_temperature": "temperature" in decision.active_features,
        "native_temperature_ovulation_apk_optional": (
            "temperature" in decision.active_features and not apk_configured
        ),
        "native_temperature_ovulation_apk_configured": apk_configured,
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def cmd_import_auth(args: argparse.Namespace) -> int:
    settings = load_settings()
    try:
        import_credentials(
            Path(args.source),
            settings.credentials_file,
            args.region or settings.region,
        )
    except (XiaomiLoginError, OSError, json.JSONDecodeError) as exc:
        print(f"Import failed: {exc}", file=sys.stderr)
        return 1
    print(f"Imported Xiaomi session into {settings.credentials_file}")
    return 0


def cmd_show_config(args: argparse.Namespace) -> int:
    settings = load_settings()
    try:
        active_backend = resolve_storage_backend(settings) or "unconfigured"
    except ValueError:
        active_backend = "invalid"
    print(json.dumps({
        "region": settings.region,
        "health_host": settings.health_host,
        "credentials_file": str(settings.credentials_file),
        "storage_backend": active_backend,
        "postgres_configured": bool(getattr(settings, "database_url", None)),
        "supabase_configured": bool(
            settings.supabase_url and settings.supabase_service_role_key
        ),
        "user_agent": settings.user_agent,
    }, ensure_ascii=False, indent=2))
    return 0


def cmd_init_db(args: argparse.Namespace) -> int:
    settings = load_settings()
    dsn = (
        args.dsn
        or (os.getenv("MIGRATION_DATABASE_URL") or "").strip()
        or getattr(settings, "database_url", None)
        or ""
    ).strip()
    if not dsn:
        print(
            "PostgreSQL MIGRATION_DATABASE_URL, DATABASE_URL, or --dsn "
            "is required to initialize the database.",
            file=sys.stderr,
        )
        return 2
    try:
        init_postgres_schema(dsn)
    except Exception as exc:
        print(f"Database initialization failed: {type(exc).__name__}", file=sys.stderr)
        return 1
    print(json.dumps({"status": "ok", "backend": "postgres"}, ensure_ascii=False))
    return 0


def _run_probe(path: str, payload: dict, record_type: str, save: bool) -> int:
    settings = load_settings()
    creds = load_credentials(settings.credentials_file, settings.region)

    with XiaomiHealthClient(settings, creds) as client:
        result = client.encrypted_post(path, payload)

    out = {
        "status_code": result.status_code,
        "request_id": result.request_id,
        "record_type": record_type,
        "response": result.json_data if result.json_data is not None else result.text,
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))

    if save:
        try:
            store = _store_from_settings(settings)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        if store is None:
            print(
                "Storage backend is not configured (configure DATABASE_URL or Supabase); "
                "response was not saved.",
                file=sys.stderr,
            )
            return 2
        store.save_raw(record_type=record_type, payload=out)
        print(f"Saved diagnostic raw response as record_type={record_type!r}.", file=sys.stderr)

    return 0 if 200 <= result.status_code < 300 else 1


def cmd_probe(args: argparse.Namespace) -> int:
    try:
        payload = json.loads(args.payload)
    except json.JSONDecodeError as exc:
        print(f"Invalid --payload JSON: {exc}", file=sys.stderr)
        return 2
    return _run_probe(args.path, payload, args.record_type, args.save)


def cmd_discover(args: argparse.Namespace) -> int:
    settings = load_settings()
    try:
        store = _store_from_settings(settings)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if store is None:
        print(
            "Storage backend is required for discovery state and normalized storage "
            "(configure DATABASE_URL or Supabase).",
            file=sys.stderr,
        )
        return 2
    if args.history_window_days <= 0:
        print("--history-window-days must be positive.", file=sys.stderr)
        return 2

    creds = load_credentials(settings.credentials_file, settings.region)
    backfill_start_time = (
        args.backfill_start_time
        if args.backfill_start_time is not None
        else 0
    )

    def progress(message: str) -> None:
        print(message, file=sys.stderr, flush=True)

    print(
        "Starting normalized discovery; initial history policy: "
        "sleep=365 days, menstruation=all available history, others=30 days; "
        "completed keys resume from checkpoint; "
        f"history window={args.history_window_days} day(s).",
        file=sys.stderr,
        flush=True,
    )
    try:
        with XiaomiHealthClient(settings, creds) as client:
            result = AutoDiscoveryRunner(
                client=client,
                store=store,
                history_window_seconds=args.history_window_days * 24 * 60 * 60,
                progress=progress,
            ).run(
                backfill_start_time=backfill_start_time,
                latest_limit=args.latest_limit,
            )
    except KeyboardInterrupt:
        print(
            "\nInterrupted. Completed history windows were checkpointed; "
            "the next run will resume from the saved checkpoint.",
            file=sys.stderr,
            flush=True,
        )
        return 130
    except DiscoveryError as exc:
        print(f"Discovery failed: {exc}", file=sys.stderr)
        return 1
    except httpx.TransportError as exc:
        print(f"Xiaomi network request failed after retries: {exc}", file=sys.stderr)
        return 1

    print(json.dumps({
        "discovered_keys": result.discovered_keys,
        "new_keys": result.new_keys,
        "discovered_count": len(result.discovered_keys),
        "new_count": len(result.new_keys),
    }, ensure_ascii=False, indent=2))
    return 0


def cmd_explore_special(args: argparse.Namespace) -> int:
    settings = load_settings()
    try:
        store = _store_from_settings(settings)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if store is None:
        print(
            "Storage backend is required to preserve special-endpoint raw payloads "
            "(configure DATABASE_URL or Supabase).",
            file=sys.stderr,
        )
        return 2

    end_time = args.end_time if args.end_time is not None else int(time.time())
    start_time = (
        args.start_time
        if args.start_time is not None
        else end_time - 30 * 24 * 60 * 60
    )
    probes = default_special_probes(
        start_time=start_time,
        end_time=end_time,
    )

    if args.category != "all":
        probes = [probe for probe in probes if probe.category == args.category]

    if args.female_path:
        try:
            female_payload = json.loads(args.female_payload)
        except json.JSONDecodeError as exc:
            print(f"Invalid --female-payload JSON: {exc}", file=sys.stderr)
            return 2
        if not isinstance(female_payload, dict):
            print("--female-payload must decode to a JSON object.", file=sys.stderr)
            return 2
        if args.category in ("all", "female_health"):
            probes.append(SpecialProbe(
                name="female_health",
                category="female_health",
                path=args.female_path,
                payload=female_payload,
            ))
    elif args.category == "female_health":
        print(
            "No verified Xiaomi female-health endpoint is hard-coded. "
            "Pass --female-path after it is observed from real app traffic.",
            file=sys.stderr,
        )
        return 2

    creds = load_credentials(settings.credentials_file, settings.region)
    with XiaomiHealthClient(settings, creds) as client:
        results = run_special_probes(client=client, store=store, probes=probes)

    print(json.dumps({
        "probes": [
            {
                "category": row["category"],
                "name": row["name"],
                "path": row["path"],
                "status_code": row["status_code"],
                "page": row.get("page"),
            }
            for row in results
        ]
    }, ensure_ascii=False, indent=2))
    return 0


def cmd_probe_presets(args: argparse.Namespace) -> int:
    presets = load_presets(Path(args.file))
    failures = 0
    for preset in presets:
        print(f"\n=== {preset.record_type} ===")
        rc = _run_probe(
            preset.path,
            preset.payload,
            preset.record_type,
            args.save,
        )
        failures += int(rc != 0)
    return 0 if failures == 0 else 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="mi-health-link")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser(
        "login",
        help="Sign in to Xiaomi Account (QR code by default; --password for password login).",
    )
    s.add_argument("--username", help="Use password login with this Xiaomi email/phone.")
    s.add_argument(
        "--password",
        action="store_true",
        help="Use interactive email/phone + password login instead of QR scan.",
    )
    s.add_argument(
        "--qr",
        action="store_true",
        help="Use QR code login (default when neither --password nor --username is given).",
    )
    s.add_argument(
        "--timeout",
        type=int,
        default=300,
        help="Maximum seconds to wait for QR scan confirmation (default: 300).",
    )
    s.add_argument("--region")
    s.add_argument("--sid", default="miothealth")
    s.add_argument(
        "--skip-device-check",
        action="store_true",
        help="Skip post-login wearable capability detection.",
    )
    s.set_defaults(func=cmd_login)

    s = sub.add_parser(
        "devices",
        help="Inspect bound Xiaomi wearables and dynamically detected hardware capabilities.",
    )
    s.set_defaults(func=cmd_devices)

    s = sub.add_parser("import-auth")
    s.add_argument("--source", required=True)
    s.add_argument("--region")
    s.set_defaults(func=cmd_import_auth)

    s = sub.add_parser("show-config")
    s.set_defaults(func=cmd_show_config)

    s = sub.add_parser(
        "init-db",
        help="Apply the standalone PostgreSQL bootstrap schema idempotently.",
    )
    s.add_argument("--dsn", default=None, help="PostgreSQL connection URI; defaults to DATABASE_URL.")
    s.set_defaults(func=cmd_init_db)

    s = sub.add_parser(
        "migrate-postgres",
        help="Read-only migration and verification from Supabase into PostgreSQL.",
        parents=[build_migrate_parser()],
        add_help=False,
    )
    s.set_defaults(func=run_migrate_postgres)

    s = sub.add_parser("probe")
    s.add_argument("--path", required=True)
    s.add_argument("--payload", required=True)
    s.add_argument("--record-type", required=True)
    s.add_argument("--save", action=argparse.BooleanOptionalAction, default=False)
    s.set_defaults(func=cmd_probe)

    s = sub.add_parser("discover")
    s.add_argument(
        "--latest-limit",
        type=int,
        default=30,
        help="Per-key limit used by Xiaomi's latest fitness endpoint.",
    )
    s.add_argument(
        "--backfill-start-time",
        type=int,
        default=None,
        help="Optional absolute Unix lower bound; per-key initial history policy applies by default.",
    )
    s.add_argument(
        "--history-window-days",
        type=int,
        default=30,
        help="Split history backfill into windows of this many days (default: 30).",
    )
    s.set_defaults(func=cmd_discover)

    s = sub.add_parser("explore-special")
    s.add_argument(
        "--category",
        choices=("all", "profile", "workout", "female_health"),
        default="all",
    )
    s.add_argument(
        "--start-time",
        type=int,
        default=None,
        help="Unix start time for special history probes (default: 30 days ago).",
    )
    s.add_argument("--end-time", type=int)
    s.add_argument(
        "--female-path",
        help="Verified female-health endpoint path observed from Xiaomi app traffic.",
    )
    s.add_argument("--female-payload", default="{}")
    s.set_defaults(func=cmd_explore_special)

    s = sub.add_parser("probe-presets")
    s.add_argument("--file", default="presets.json")
    s.add_argument("--save", action=argparse.BooleanOptionalAction, default=False)
    s.set_defaults(func=cmd_probe_presets)

    return p


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    raise SystemExit(args.func(args))


if __name__ == "__main__":
    main()
