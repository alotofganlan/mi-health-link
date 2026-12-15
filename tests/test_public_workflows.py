import re
from pathlib import Path


WORKFLOWS = Path(__file__).parents[1] / ".github" / "workflows"


def _workflow_names(workflows: Path) -> set[str]:
    return {
        path.name
        for pattern in ("*.yml", "*.yaml")
        for path in workflows.glob(pattern)
    }


def test_public_repository_contains_only_safe_public_workflows() -> None:
    assert _workflow_names(WORKFLOWS) == {"ci.yml", "docker.yml"}


def test_ci_is_safe_for_public_forks() -> None:
    ci = (WORKFLOWS / "ci.yml").read_text(encoding="utf-8")
    assert "pull_request:" in ci and "push:" in ci
    assert "secrets." not in ci and "workflow_dispatch:" not in ci
    assert "deploy-vps" not in ci


def test_docker_workflow_is_safe_for_public_forks() -> None:
    docker_wf = (WORKFLOWS / "docker.yml").read_text(encoding="utf-8")
    assert "pull_request:" in docker_wf and "push:" in docker_wf
    assert "deploy-vps" not in docker_wf
    assert "MI_HEALTH_MENSTRUAL_APK" not in docker_wf
    secret_refs = set(re.findall(r"secrets\.([A-Za-z0-9_]+)", docker_wf))
    assert secret_refs <= {"GITHUB_TOKEN"}
