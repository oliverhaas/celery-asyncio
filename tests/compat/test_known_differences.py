"""The list of known differences is complete, readable and up to date."""

import re
from pathlib import Path

import pytest

from . import known

DOCS = Path(__file__).parents[2] / "docs"
ENTRIES = [pytest.param(entry, id=entry["cause"]) for entry in known.entries()]


@pytest.mark.parametrize("entry", ENTRIES)
def test_entry_says_what_kind_it_is_and_why(entry):
    assert entry["kind"] in known.KINDS
    assert entry["reason"].strip()
    assert entry.keys() <= {"cause", "kind", "reason", "docs", *known.AREAS}
    assert any(entry.get(area) for area in known.AREAS)
    assert entry["kind"] != "deliberate" or "docs" in entry


@pytest.mark.parametrize("entry", [param for param in ENTRIES if "docs" in param.values[0]])
def test_entry_points_to_a_heading_that_exists(entry):
    page, _, heading = entry["docs"].partition("#")
    headings = re.findall(r"^#+ (.+)$", (DOCS / page).read_text("utf-8"), re.MULTILINE)
    assert headings.count(heading) == 1
    assert heading.startswith("v") or page != "reference/changelog.md", "take the heading of the release"


@pytest.mark.parametrize("area", known.AREAS)
def test_no_difference_is_listed_twice(area):
    lines = [line for entry in known.entries() for line in known.lines_of(entry, area)]
    assert sorted(lines) == sorted(set(lines))


@pytest.mark.parametrize("area", known.AREAS)
@pytest.mark.parametrize("entry", ENTRIES)
def test_listed_differences_still_exist(entry, area):
    lines = [line for line in known.lines_of(entry, area) if known.can_be_checked(area, line)]
    known.check_still_there(entry, lines, known.found(area))
