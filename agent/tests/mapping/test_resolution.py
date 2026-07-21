from conversion_agent.mapping.match import DeterministicPart, resolve_row_parts
from conversion_agent.mapping.model import Section, SourceRow


def cascading_section(source: str = "Legacy permit") -> tuple[Section, SourceRow]:
    row = SourceRow(3, (source,), ("", ""))
    section = Section(
        tab="Permits",
        title="Permit Type Class",
        src_cols=[1],
        dst_cols=[2, 3],
        notes_col=4,
        header_row=2,
        rows=[row],
        dest_lists=[["Building", "Zoning"], ["Commercial", "Residential"]],
        cascade={"Building": ["Commercial", "Residential"], "Zoning": ["Residential"]},
    )
    return section, row


def test_deterministic_resolution_can_retain_parent_without_child() -> None:
    section, row = cascading_section()
    row.values = ("Building", "Unknown")

    assert resolve_row_parts(section, row) == (
        DeterministicPart("Building", "exact", 1.0),
        None,
    )


def test_deterministic_child_is_constrained_by_resolved_parent() -> None:
    section, row = cascading_section()
    row.values = ("Building", "Commercial")

    parts = resolve_row_parts(section, row)

    assert parts[0].value == "Building"
    assert parts[1].value == "Commercial"


def test_deterministic_resolution_exposes_a_single_destination_match() -> None:
    row = SourceRow(3, ("Building",), ("",))
    section = Section(
        tab="Permits",
        title="Permit Type",
        src_cols=[1],
        dst_cols=[2],
        notes_col=3,
        header_row=2,
        rows=[row],
        dest_lists=[["Building", "Zoning"]],
    )

    assert resolve_row_parts(section, row) == (DeterministicPart("Building", "exact", 1.0),)
