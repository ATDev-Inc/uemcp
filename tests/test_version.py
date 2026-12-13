"""The version is written in two places; a release must not ship them out of step."""

import re
from pathlib import Path

import uemcp


def test_package_version_matches_pyproject():
    pyproject = (Path(__file__).parent.parent / "pyproject.toml").read_text(encoding="utf-8")
    declared = re.search(r'^version = "([^"]+)"$', pyproject, re.MULTILINE)
    assert declared, "no version line in pyproject.toml"
    assert uemcp.__version__ == declared.group(1)


def test_changelog_has_an_entry_for_this_version():
    changelog = (Path(__file__).parent.parent / "CHANGELOG.md").read_text(encoding="utf-8")
    assert f"## [{uemcp.__version__}]" in changelog
