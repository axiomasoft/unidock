"""E13 conflict controls, generated without any corpus document."""

import base64
import io
import subprocess
import zipfile
from xml.etree import ElementTree

from adapters.providers.protocol import CHANNELS, Packet, strict


def false_layer():
    content = (
        b"0 G 1 w 0 0 64 32 re S 32 0 m 32 32 l S "
        b"0.8 0 0 rg 8 8 16 16 re f "
        b"BT /F 10 Tf 3 Tr 9 10 Td (999) Tj ET"
    )
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 64 32] /Contents 4 0 R "
        b"/Resources << /Font << /F 5 0 R >> >> >> >>",
        b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    doc = b"%PDF-1.4\n"
    offsets = []
    for i, body in enumerate(objects, 1):
        offsets.append(len(doc))
        doc += f"{i} 0 obj\n".encode() + body + b"\nendobj\n"
    start = len(doc)
    doc += b"xref\n0 6\n0000000000 65535 f \n"
    for pos in offsets:
        doc += b"%010d 00000 n \n" % pos
    return doc + b"trailer << /Size 6 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % start


def inspect_pdf(data):
    def run(*cmd):
        return subprocess.run(
            cmd, input=data, capture_output=True, timeout=4, check=True
        ).stdout

    text = run("pdftotext", "-", "-").strip().decode()
    frame = run("pdftoppm", "-r", "72", "-singlefile", "-")
    header, pixels = frame.split(b"\n255\n")
    assert header == b"P6\n64 32"
    return text, pixels[3 * (16 * 64 + 16)]


def workbook():
    ns = "http://schemas.openxmlformats.org"
    sheet = ns + "/spreadsheetml/2006/main"
    rel = ns + "/officeDocument/2006/relationships"

    def link(kind, target):
        return f'<Relationships xmlns="{ns}/package/2006/relationships"><Relationship Id="rId1" Type="{rel}/{kind}" Target="{target}"/></Relationships>'

    rows = "".join(
        f'<row r="{n}"><c r="A{n}"><v>{n}</v></c></row>' for n in range(1, 1001)
    )
    rows += '<row r="1001"><c r="A1001"><v>27</v></c><c r="B1001"><f>A1001*3</f></c><c r="C1001"><v>88</v></c></row>'
    raw = io.BytesIO()
    with zipfile.ZipFile(raw, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(
            "[Content_Types].xml",
            f'<Types xmlns="{ns}/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/></Types>',
        )
        z.writestr("_rels/.rels", link("officeDocument", "xl/workbook.xml"))
        z.writestr(
            "xl/_rels/workbook.xml.rels", link("worksheet", "worksheets/sheet1.xml")
        )
        z.writestr(
            "xl/workbook.xml",
            f'<workbook xmlns="{sheet}" xmlns:r="{rel}"><sheets><sheet name="S" sheetId="1" r:id="rId1"/></sheets></workbook>',
        )
        z.writestr(
            "xl/worksheets/sheet1.xml",
            f'<worksheet xmlns="{sheet}"><sheetData>{rows}</sheetData></worksheet>',
        )
    return raw.getvalue()


def tail_packet():
    with zipfile.ZipFile(io.BytesIO(workbook())) as z:
        sheet = ElementTree.fromstring(z.read("xl/worksheets/sheet1.xml"))
    rows = sheet.findall(".//{*}row")
    assert len(rows) == 1001 and all(r.get("r") != "1001" for r in rows[:1000])
    tail = rows[-1]
    assert tail[1].find("{*}v") is None
    packet = Packet(
        ("A1001", "B1001"), ("C1001",), ElementTree.tostring(tail, encoding="unicode")
    )
    return packet, {c.get("r"): c.findtext("{*}v") for c in tail[:2]}


def inspect_wire(body):
    parts = body["input"][0]["content"]
    text = strict(parts[0]["text"])["text"]
    if len(parts) == 1:
        return text or None
    element = parts[1]
    if element["type"] == "input_file":
        pdf = base64.b64decode(element["file_data"].split(",")[1])
        hidden, red = inspect_pdf(pdf)
        assert hidden != str(red)
        return str(red)
    return None


def grid_result(packet):
    parts = CHANNELS["responses"].prepare("trial", packet)["input"][0]["content"]
    wire = strict(parts[0]["text"])
    row = ElementTree.fromstring(wire["text"])
    return packet.validate(
        {c.get("r"): c.findtext("{*}v") for c in row if c.get("r") in wire["targets"]}
    )
