"""The root maintenance contract links every unit, as maintenance discovery requires.

Discovery rejects the whole repository if a unit has an invalid filename,
is missing from ``MAINTENANCE.md`` or carries YAML frontmatter.
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_INLINE = re.compile(r"\]\(\s*<?(?:\./)?(maintenance/[^\s)#>]+)")
_REFERENCE = re.compile(r"^\s*\[[^]\n]+\]:\s*<?(?:\./)?(maintenance/[^\s#>]+)", re.MULTILINE)


def _linked() -> set[str]:
    text = (ROOT / "MAINTENANCE.md").read_text(encoding="utf-8")
    return set(_INLINE.findall(text)) | set(_REFERENCE.findall(text))


def _units() -> set[str]:
    return {f"maintenance/{p.name}" for p in (ROOT / "maintenance").glob("*.md")}


def test_every_maintenance_unit_is_linked_from_the_root_contract():
    assert sorted(_units() - _linked()) == []


def test_every_linked_maintenance_unit_exists():
    assert sorted(_linked() - _units()) == []


def test_maintenance_unit_names_are_accepted_by_discovery():
    invalid = sorted(
        unit for unit in _units()
        if not re.fullmatch(r"maintenance/[a-z][a-z0-9]*(?:-[a-z0-9]+)*\.md", unit)
        or re.fullmatch(r"maintenance/(?:readme|index|manifest|part-?\d+)\.md", unit)
    )
    assert invalid == []


def test_maintenance_units_have_no_frontmatter():
    with_frontmatter = sorted(
        unit for unit in _units()
        if re.match(r"^---\r?\n", (ROOT / unit).read_text(encoding="utf-8"))
    )
    assert with_frontmatter == []
