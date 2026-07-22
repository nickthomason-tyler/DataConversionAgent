"""Shared OOXML cell semantics for mapping workbook reads and writes."""

from __future__ import annotations

from typing import Any

NS_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"


def cell_is_occupied(cell: Any) -> bool:
    """Return whether a cell stores content rather than style alone.

    openpyxl serializes an explicit empty string as ``t="inlineStr"`` with no
    ``<is>`` child.  The type marker is therefore data-bearing occupancy, while
    an otherwise empty cell carrying only ``s="..."`` remains writable.
    """
    return cell.get("t") == "inlineStr" or any(
        cell.find(f"{{{NS_MAIN}}}{tag}") is not None for tag in ("f", "v", "is")
    )
