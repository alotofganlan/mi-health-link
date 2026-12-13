from pathlib import Path


def test_private_deploy_workflow_is_excluded_from_public_repo():
    assert not Path(".github/workflows/deploy-vps.yml").exists()


def test_active_deploy_assets_use_mi_health_link_identity():
    asset_paths = (
        "deploy/mi-health-link-auto-sync.service",
        "deploy/mi-health-link-auto-sync.timer",
        "deploy/mi-health-link-mcp.service",
        "deploy/mi-health-link-nightscout-sync.service",
        "deploy/mi-health-link-nightscout-sync.timer",
        "deploy/mi-health-link-nightscout-sync-runner.sh",
    )

    for path in asset_paths:
        assert Path(path).exists(), path

    auto_sync_service = Path(asset_paths[0]).read_text(encoding="utf-8")
    assert "WorkingDirectory=%h/mi-health-link" in auto_sync_service
    assert "%h/mi-health-link/.venv/bin/mi-health-link-auto-sync" in auto_sync_service


def test_removed_polling_runtime_files_stay_removed():
    for path in (
        "src/mi_health_link/wake_probe.py",
        "src/mi_health_link/wake_monitor.py",
        "src/mi_health_link/wake_detector.py",
        "deploy/xiaomi-health-wake-monitor.service",
        ".github/workflows/deploy-wake-monitor.yml",
    ):
        assert not Path(path).exists(), path
