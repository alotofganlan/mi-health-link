import re
from pathlib import Path


ROOT = Path(__file__).parents[1]


def test_public_runtime_has_no_gmail_trigger() -> None:
    assert not (ROOT / "gmail_morning_report.py").exists()
    assert not (ROOT / "src/mi_health_link/gmail_morning_report.py").exists()

    public_configuration = "\n".join(
        (ROOT / name).read_text(encoding="utf-8")
        for name in (
            ".env.example",
            "README.md",
            "DEPLOYMENT.md",
            "PRIVACY.md",
            "PROJECT_STATUS.md",
            "docs/SLACK_SETUP.md",
            "pyproject.toml",
        )
    )
    assert "GMAIL_" not in public_configuration
    assert "Gmail" not in public_configuration


def test_readme_explains_nightscout_cgm_pipeline() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")

    for expected in (
        "欧态动态血糖仪",
        "Nightscout",
        "Supabase",
        "每 5 分钟",
        "blood_sugar",
        "写回小米云",
    ):
        assert expected in readme


def test_slack_setup_documents_the_production_trigger_contract() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    guide = (ROOT / "docs/SLACK_SETUP.md").read_text(encoding="utf-8")

    assert "docs/SLACK_SETUP.md" in readme
    for expected in (
        "User Token Scopes",
        "chat:write",
        "SLACK_USER_TOKEN",
        "SLACK_CHANNEL_ID",
        "Xiaomi Health morning report ready",
        "get_morning_context(report_id)",
        "data_coverage",
    ):
        assert expected in guide


def test_readme_contains_copyable_morning_report_prompt() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")

    section_match = re.search(
        r"(?ms)^### (?:\d+\. )?按需配置自动晨报\s*$\n"
        r"(?P<section>.*?)(?=^#{1,3} |\Z)",
        readme,
    )
    assert section_match is not None
    prompt_blocks = re.findall(
        r"(?ms)^```text\s*$\n(.*?)^```\s*$",
        section_match.group("section"),
    )
    assert len(prompt_blocks) == 1
    prompt = prompt_blocks[0]

    for text in (
        "Xiaomi Health morning report ready",
        "report_id",
        "report_kind",
        "get_morning_context(report_id)",
        "data_coverage",
        "partial",
        "sync_failed",
        "不要猜测缺失数据",
        "不要重复等待同一个 report_id 更新",
        "不要把完整健康内容重新发送到 Slack",
    ):
        assert text in prompt


def test_license_uses_public_project_identity() -> None:
    license_text = (ROOT / "LICENSE").read_text(encoding="utf-8")
    assert license_text.startswith("MIT License")
    assert "Copyright (c) 2026 mi-health-link contributors" in license_text
