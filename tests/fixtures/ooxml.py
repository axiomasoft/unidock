"""Minimal deterministic OOXML workbook builder shared by tests and experiments."""

from io import BytesIO
from zipfile import ZipFile, ZipInfo

MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PACKAGE = "http://schemas.openxmlformats.org/package/2006"
TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml"


def workbook(rows):
    def link(kind, target):
        return (
            f'<Relationships xmlns="{PACKAGE}/relationships"><Relationship Id="rId1" '
            f'Type="{REL}/{kind}" Target="{target}"/></Relationships>'
        )

    data = BytesIO()
    with ZipFile(data, "w") as archive:
        archive.writestr(
            ZipInfo("[Content_Types].xml"),
            f'<Types xmlns="{PACKAGE}/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            f'<Override PartName="/xl/workbook.xml" ContentType="{TYPE}.sheet.main+xml"/>'
            f'<Override PartName="/xl/worksheets/sheet1.xml" ContentType="{TYPE}.worksheet+xml"/></Types>',
        )
        archive.writestr(ZipInfo("_rels/.rels"), link("officeDocument", "xl/workbook.xml"))
        archive.writestr(
            ZipInfo("xl/workbook.xml"),
            f'<workbook xmlns="{MAIN}" xmlns:r="{REL}">'
            '<sheets><sheet name="Grid" sheetId="1" r:id="rId1"/></sheets></workbook>',
        )
        archive.writestr(ZipInfo("xl/_rels/workbook.xml.rels"), link("worksheet", "worksheets/sheet1.xml"))
        archive.writestr(
            ZipInfo("xl/worksheets/sheet1.xml"),
            f'<worksheet xmlns="{MAIN}"><sheetData>{"".join(rows)}</sheetData></worksheet>',
        )
    return data.getvalue()
