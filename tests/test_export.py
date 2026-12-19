"""Excel workbook builder tests."""

from io import BytesIO

from openpyxl import load_workbook

from chatdb.main import build_xlsx


def test_build_xlsx_header_styles_and_values():
    columns = ["name", "price"]
    rows = [
        {"name": "Small widget", "price": 9.99},
        {"name": "Gadget pro", "price": 49.9},
    ]

    buffer = build_xlsx(columns, rows)
    workbook = load_workbook(BytesIO(buffer.getvalue()))
    sheet = workbook.active

    assert sheet.max_row == 3
    assert [sheet.cell(1, i).value for i in (1, 2)] == columns
    assert sheet.cell(1, 1).font.bold is True
    assert sheet.freeze_panes == "A2"
    assert sheet.cell(2, 1).value == "Small widget"
    assert abs(sheet.cell(2, 2).value - 9.99) < 1e-9
    # Auto-sized column widths are set and bounded.
    assert sheet.column_dimensions["A"].width > 5
    assert sheet.column_dimensions["A"].width <= 60


def test_build_xlsx_empty_result():
    buffer = build_xlsx(["n"], [])
    workbook = load_workbook(BytesIO(buffer.getvalue()))
    assert workbook.active.max_row == 1  # header only
