from pathlib import Path
import importlib.util
import tomllib


ROOT = Path(__file__).parents[1]


def test_project_uses_new_identity() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    assert project["name"] == "mi-health-link"
    assert set(project["scripts"]) == {
        "mi-health-link",
        "mi-health-link-s4",
        "mi-health-link-s4-normalize",
        "mi-health-link-s4-audit",
        "mi-health-link-auto-sync",
        "mi-health-link-nightscout-sync",
        "mi-health-link-blood-glucose",
        "mi-health-link-mcp",
    }
    assert (ROOT / "src/mi_health_link/__init__.py").is_file()
    assert not (ROOT / "src/xiaomi_health_sync").exists()
    assert importlib.util.find_spec("mi_health_link") is not None
