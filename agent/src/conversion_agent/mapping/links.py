"""Which sections describe the same legacy record, so one decision can inform another.

The conversion tool lists a legacy record's identifying columns first. A fee
section keyed by (permit type, sub type, fee) therefore extends the type
section keyed by (permit type, sub type): the same legacy type appears in
both, and what was decided for it in the shorter section is context for every
row of the longer one.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from .model import Section


@dataclass(frozen=True)
class SectionLink:
    related: Section
    width: int  # leading source columns shared with the related section


def _folded(section: Section) -> tuple[str, ...]:
    headers = tuple(" ".join(header.split()).casefold() for header in section.src_headers)
    return headers if len(headers) == len(section.src_cols) and all(headers) else ()


def find_links(
    sections: Sequence[Section], reference: Sequence[Section] | None = None
) -> dict[str, SectionLink]:
    """Link each section to the one on its tab whose source columns it extends.

    ``reference`` is the pool to look for related sections in; it defaults to
    ``sections`` and is wider when a run maps only part of the workbook.
    """
    pool = sections if reference is None else reference
    links: dict[str, SectionLink] = {}
    for section in sections:
        headers = _folded(section)
        best: SectionLink | None = None
        for other in pool:
            theirs = _folded(other)
            if (
                other.key == section.key
                or other.tab != section.tab
                or not theirs
                or len(theirs) >= len(headers)
                or headers[: len(theirs)] != theirs
            ):
                continue
            if best is None or len(theirs) > best.width:
                best = SectionLink(other, len(theirs))
        if best is not None:
            links[section.key] = best
    return links
