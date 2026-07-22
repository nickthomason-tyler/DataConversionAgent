from __future__ import annotations

import json
import shutil
import zipfile
from pathlib import Path

import openpyxl
from lxml import etree

from conversion_agent.mapping import workbook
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
