from pathlib import Path


WORKFLOWS = Path(__file__).parents[1] / ".github" / "workflows"


def _workflow_names(workflows: Path) -> set[str]:
    return {
        path.name
        for pattern in ("*.yml", "*.yaml")
        for path in workflows.glob(pattern)
    }


def test_public_repository_contains_only_ci_workflow() -> None:
    assert _workflow_names(WORKFLOWS) == {"ci.yml"}


def test_ci_is_safe_for_public_forks() -> None:
    ci = (WORKFLOWS / "ci.yml").read_text(encoding="utf-8")
    assert "pull_request:" in ci and "push:" in ci
    assert "secrets." not in ci and "workflow_dispatch:" not in ci
    assert "deploy-vps" not in ci
