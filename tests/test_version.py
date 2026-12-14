"""The version is written in two places; a release must not ship them out of step."""

import re
from pathlib import Path

import uemcp


def test_package_version_matches_pyproject():
    pyproject = (Path(__file__).parent.parent / "pyproject.toml").read_text(encoding="utf-8")
    declared = re.search(r'^version = "([^"]+)"$', pyproject, re.MULTILINE)
    assert declared, "no version line in pyproject.toml"
    assert uemcp.__version__ == declared.group(1)


def test_ci_tests_the_oldest_mcp_the_package_allows():
    root = Path(__file__).parent.parent
    pyproject = (root / "pyproject.toml").read_text(encoding="utf-8")
    floor = re.search(r'"mcp>=([0-9.]+),<3"', pyproject)
    assert floor, "no mcp range in pyproject.toml"
    workflow = (root / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert f'uv pip install "mcp=={floor.group(1)}"' in workflow


def test_changelog_has_an_entry_for_this_version():
    changelog = (Path(__file__).parent.parent / "CHANGELOG.md").read_text(encoding="utf-8")
    assert f"## [{uemcp.__version__}]" in changelog
