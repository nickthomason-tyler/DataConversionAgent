from __future__ import annotations

import json
import shutil
import zipfile
from pathlib import Path

import openpyxl
from lxml import etree

from conversion_agent.core.errors import OutputError
from conversion_agent.mapping import match, service, workbook, writeback
from conversion_agent.mapping.apply import apply_typed
from conversion_agent.mapping.backends import MappingBatchRequest, MappingDecision
from conversion_agent.mapping.model import Proposal
from conversion_agent.mapping.resolution import ResolutionEngine
from conversion_agent.mapping.validation import validate_proposal_document
from conversion_agent.mapping.writeback import NS_MAIN


def _mapping_workbook(path: Path) -> None:
    book = openpyxl.Workbook()
    visible = book.active
    visible.title = "Permits"
    visible.append(["Type"])
    visible.append(["Source DB", "Destination DB", "Destination DB"])
    visible.append(["Legacy", "Parent", "Child"])
    visible.append(["exact", "Parent ", None])
    visible.append(["invalid", " Parent ", None])
    visible.append(["whitespace", "   ", None])
    visible.append(["formula", '=""', None])
    visible.append(["empty inline", None, None])

    hidden = book.create_sheet("Permits Hidden")
    hidden.sheet_state = "hidden"
    hidden.append(["Type", 1, 2])
    hidden.append(["Type.head", None, None, "Parent "])
    hidden.append(["Type.head", None, None, "Child"])
    hidden.append(["Parent ", None, 1, "Child"])

    lookup = book.create_sheet("LookupSpec")
    lookup.append(
        [
            "spec",
            None,
            None,
            None,
            json.dumps(
                {
                    "modules": {
                        "Permits": {
                            "typeQueries": {
                                "Type": {
                                    "source": {"columns": ["LEGACY"]},
                                    "destination": {"columns": ["PARENT", "CHILD"]},
                                }
                            }
                        }
                    }
                }
            ),
        ]
    )
    book.save(path)
    book.close()

    staged = path.with_suffix(".staged.xlsx")
    with zipfile.ZipFile(path) as source, zipfile.ZipFile(staged, "w") as target:
        for item in source.infolist():
            content = source.read(item.filename)
            if item.filename == "xl/worksheets/sheet1.xml":
                root = etree.fromstring(content)
                row = root.xpath(".//m:row[@r='8']", namespaces={"m": NS_MAIN})[0]
                empty = etree.SubElement(row, f"{{{NS_MAIN}}}c", r="B8", t="inlineStr")
                etree.SubElement(empty, f"{{{NS_MAIN}}}is")
                content = etree.tostring(root, xml_declaration=True, encoding="UTF-8")
            target.writestr(item, content)
    shutil.move(staged, path)


def test_parser_preserves_exact_destinations_and_physical_occupancy(tmp_path: Path) -> None:
    path = tmp_path / "occupied-destinations.xlsx"
    _mapping_workbook(path)

    model = workbook.load(str(path))

    rows = {row.values[0]: row for row in model.sections[0].rows}
    assert rows["exact"].existing == ("Parent ", "")
    assert rows["exact"].existing_occupied == (True, False)
    assert rows["exact"].existing_formulas == (False, False)
    assert rows["invalid"].existing == (" Parent ", "")
    assert rows["whitespace"].existing == ("   ", "")
    assert rows["whitespace"].existing_occupied == (True, False)
    assert rows["formula"].existing == ("", "")
    assert rows["formula"].existing_occupied == (True, False)
    assert rows["formula"].existing_formulas == (True, False)
    assert rows["empty inline"].existing == ("", "")
    assert rows["empty inline"].existing_occupied == (True, False)
    assert rows["empty inline"].existing_formulas == (False, False)


def _no_is_inline_string_workbook(path: Path) -> None:
    book = openpyxl.Workbook()
    visible = book.active
    visible.title = "Permits"
    visible.append(["Type"])
    visible.append(["Source DB", "Destination DB"])
    visible.append(["Legacy", "Destination"])
    visible.append(["Allowed", ""])
    visible.append(["Unknown", ""])
    visible.append(["Style Allowed", None])

    hidden = book.create_sheet("Permits Hidden")
    hidden.sheet_state = "hidden"
    hidden.append(["Type", 1, 1])
    hidden.append(["Type.head", None, None, "Allowed", "Style Allowed"])

    lookup = book.create_sheet("LookupSpec")
    lookup.append(
        [
            "spec",
            None,
            None,
            None,
            json.dumps(
                {
                    "modules": {
                        "Permits": {
                            "typeQueries": {
                                "Type": {
                                    "source": {"columns": ["LEGACY"]},
                                    "destination": {"columns": ["DESTINATION"]},
                                }
                            }
                        }
                    }
                }
            ),
        ]
    )
    book.save(path)
    book.close()

    # Preserve openpyxl's native no-<is> representation in B4/B5 and add a
    # separate style-only cell to prove that physical styling remains blank.
    staged = path.with_suffix(".staged.xlsx")
    with zipfile.ZipFile(path) as source, zipfile.ZipFile(staged, "w") as target:
        for item in source.infolist():
            content = source.read(item.filename)
            if item.filename == "xl/worksheets/sheet1.xml":
                root = etree.fromstring(content)
                row = root.xpath(".//m:row[@r='6']", namespaces={"m": NS_MAIN})[0]
                etree.SubElement(row, f"{{{NS_MAIN}}}c", r="B6", s="0")
                content = etree.tostring(root, xml_declaration=True, encoding="UTF-8")
            target.writestr(item, content)
    shutil.move(staged, path)


class _RecordingBackend:
    batch_size = 250

    def __init__(self) -> None:
        self.requests: list[MappingBatchRequest] = []

    def map_batch(self, request: MappingBatchRequest) -> tuple[MappingDecision, ...]:
        self.requests.append(request)
        return tuple(
            MappingDecision(source, None, 0.1, "no faithful candidate")
            for source in request.sources
        )


def test_no_is_inline_string_is_occupied_end_to_end_but_style_only_cell_is_blank(
    tmp_path: Path,
) -> None:
    path = tmp_path / "no-is-inline-string.xlsx"
    _no_is_inline_string_workbook(path)

    with zipfile.ZipFile(path) as package:
        root = etree.fromstring(package.read("xl/worksheets/sheet1.xml"))
    cells = {
        cell.get("r"): cell
        for cell in root.findall(f".//{{{NS_MAIN}}}c")
        if cell.get("r") in {"B4", "B5", "B6"}
    }

    parsed = workbook.load(str(path))
    parsed_rows = {row.values[0]: row for row in parsed.sections[0].rows}

    resolver_model = workbook.load(str(path))
    backend = _RecordingBackend()
    ResolutionEngine(backend).resolve(resolver_model, None)

    deterministic_model = workbook.load(str(path))
    match.run(deterministic_model.sections[0])

    stats_model = workbook.load(str(path))
    stats = match.stats(stats_model.sections[0])
    report = service.build_report(stats_model)

    apply_model = workbook.load(str(path))
    application = apply_typed(
        apply_model,
        validate_proposal_document(
            {
                "proposals": [
                    {
                        "tab": "Permits",
                        "section": "Type",
                        "source": ["Allowed"],
                        "dest": ["Allowed"],
                    }
                ]
            }
        ),
    )

    conflict_model = workbook.load(str(path))
    conflict_model.sections[0].proposals[4] = Proposal(("Allowed",), "exact", 1.0)
    conflict_output = tmp_path / "conflict.xlsx"
    try:
        writeback.write(conflict_model, str(conflict_output))
    except OutputError:
        write_conflict = True
    else:
        write_conflict = False

    style_model = workbook.load(str(path))
    style_model.sections[0].proposals[6] = Proposal(("Style Allowed",), "exact", 1.0)
    style_output = tmp_path / "style-only-output.xlsx"
    writeback.write(style_model, str(style_output))
    style_book = openpyxl.load_workbook(style_output, read_only=True, data_only=True)
    style_value = style_book["Permits"]["B6"].value
    style_book.close()

    observed = {
        "native_no_is_xml": tuple(
            cells[ref].get("t") == "inlineStr" and len(cells[ref]) == 0 for ref in ("B4", "B5")
        ),
        "style_only_xml": cells["B6"].get("s") == "0" and len(cells["B6"]) == 0,
        "parsed_occupancy": tuple(
            parsed_rows[source].existing_occupied[0]
            for source in ("Allowed", "Unknown", "Style Allowed")
        ),
        "resolver_backend_requests": len(backend.requests),
        "resolver_proposal_rows": tuple(sorted(resolver_model.sections[0].proposals)),
        "deterministic_proposal_rows": tuple(sorted(deterministic_model.sections[0].proposals)),
        "stats": (stats["premapped"], stats["auto"], stats["remaining"]),
        "service_report": (report.premapped, report.fully_mapped, report.unresolved),
        "external_apply": (
            len(application.accepted),
            tuple(rejection.reason for rejection in application.rejected),
        ),
        "write_conflict": (write_conflict, conflict_output.exists()),
        "style_only_write": style_value,
    }
    assert observed == {
        "native_no_is_xml": (True, True),
        "style_only_xml": True,
        "parsed_occupancy": (True, True, False),
        "resolver_backend_requests": 0,
        "resolver_proposal_rows": (6,),
        "deterministic_proposal_rows": (6,),
        "stats": (2, 0, 1),
        "service_report": (2, 2, 1),
        "external_apply": (0, ("already mapped",)),
        "write_conflict": (True, False),
        "style_only_write": "Style Allowed",
    }


def test_parser_captures_source_and_destination_column_headers(tmp_path: Path) -> None:
    path = tmp_path / "headers.xlsx"
    _mapping_workbook(path)

    section = workbook.load(str(path)).sections[0]

    assert section.src_headers == ["Legacy"]
    assert section.dst_headers == ["Parent", "Child"]
