"""Rebuild the invented .xls inputs with xlwt 1.3.0. Tests only need the saved files."""

from datetime import datetime
from pathlib import Path

import xlwt


def make(mac):
    book = xlwt.Workbook()
    book.dates_1904 = mac
    style = xlwt.easyxf(num_format_str="YYYY-MM-DD HH:MM")
    sheet = book.add_sheet("Prix été")
    sheet.write(1, 2, "rate")
    sheet.write(1, 3, "date")
    sheet.write(2, 1, "café")
    sheet.write(2, 2, 1.25)
    sheet.write(2, 3, datetime(2025, 1, 1, 12), style)
    sheet.write(3, 1, "grain")
    sheet.write(3, 2, -15)
    sheet.write(4, 1, "outside")
    sheet.write(4, 2, 250)
    sheet = book.add_sheet("Dates")
    sheet.write(0, 0, datetime(2025, 1, 1), style)
    sheet.write(0, 1, 45)
    sheet.write(1, 0, "enabled")
    sheet.write(1, 1, True)
    sheet.write_merge(2, 3, 0, 0, "note")
    for title, rows in (
        ("Macro Metadata", [("Field", "Value"), ("country_code", "ABC")]),
        ("Accounts", [("code", "category"), ("grain", "commodity"), ("hh", "household")]),
        ("SAM", [("Account", "grain", "hh"), ("grain", 0, 45), ("hh", 45, 0)]),
    ):
        sheet = book.add_sheet(title)
        for r, row in enumerate(rows):
            for c, value in enumerate(row):
                sheet.write(r, c, value)
    book.save(str(Path(__file__).with_name("trade1904.xls" if mac else "trade1900.xls")))


if __name__ == "__main__":
    make(False)
    make(True)
    book = xlwt.Workbook()
    sheet = book.add_sheet("S")
    sheet.write(0, 0, "base")
    sheet.write(0, 1, 42)
    for r in range(1, 9):
        sheet.write(r, 0, f"row{r}")
        sheet.write(r, 1, xlwt.Formula('IF(1=1,"",7)'))
    sheet.write(9, 9, 3_000_000, xlwt.easyxf(num_format_str="YYYY-MM-DD"))
    book.save(str(Path(__file__).with_name("blank-and-date.xls")))
