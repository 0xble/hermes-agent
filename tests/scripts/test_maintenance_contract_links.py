"""The root maintenance contract links every unit, as maintenance discovery requires.

Discovery fails the whole repository closed when a ``maintenance/*.md`` unit is not
linked from ``MAINTENANCE.md`` or a unit carries YAML frontmatter, so an orphan unit
silently stops every scheduled maintenance run for this fork.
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


def test_maintenance_units_have_no_frontmatter():
    with_frontmatter = sorted(
        unit for unit in _units()
        if re.match(r"^---\r?\n", (ROOT / unit).read_text(encoding="utf-8"))
    )
    assert with_frontmatter == []
