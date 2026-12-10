"""Release-version consistency across package and citation metadata."""

import re
from pathlib import Path

from pymapgis import __version__

ROOT = Path(__file__).resolve().parents[1]


def test_release_version_is_consistent():
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    project_version = re.search(r'(?m)^version = "([^"]+)"$', pyproject)
    assert project_version is not None
    assert project_version.group(1) == __version__

    citation = (ROOT / "CITATION.cff").read_text(encoding="utf-8")
    citation_versions = re.findall(r'(?m)^\s*version: "([^"]+)"$', citation)
    assert citation_versions
    assert set(citation_versions) == {__version__}
    release_urls = re.findall(r"/releases/tag/v([0-9.]+)", citation)
    assert release_urls
    assert set(release_urls) == {__version__}
    release_dates = re.findall(r"(?m)^\s*date-released: (\d{4}-\d{2}-\d{2})$", citation)
    assert len(release_dates) == 2
    assert len(set(release_dates)) == 1

    changelog = (ROOT / "docs/CHANGELOG.md").read_text(encoding="utf-8")
    assert f"## {__version__} (" in changelog
