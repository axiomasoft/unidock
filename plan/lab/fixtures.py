"""Report 11. Synthetic PDF and XLSX only. No requests to models or remote sources."""
import io
from pathlib import Path
import subprocess
import tempfile
import xml.etree.ElementTree as ET
import zipfile
import zlib


def check(ok, label):
    if not ok:
        raise AssertionError(label)


def mixed_pdf():
    # A 200 x 200 pt page. A raster grid covers 190 x 200 pt. Text is an independent layer.
    label = b"Digitally signed: 1234567890"
    pixels = bytes(0 if x % 38 == 0 or y % 20 == 0 else 255
                   for y in range(200) for x in range(190))
    content = b"q 190 0 0 200 0 0 cm /Grid Do Q BT /F 8 Tf 5 188 Td (" + label + b") Tj ET"

    def stream(meta, data):
        return (b"<< " + meta + b" /Length " + str(len(data)).encode() +
                b" >>\nstream\n" + data + b"\nendstream")

    objects = [b"<< /Type /Catalog /Pages 2 0 R >>",
               b"<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
               b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] /Contents 4 0 R "
               b"/Resources << /Font << /F 5 0 R >> /XObject << /Grid 6 0 R >> >> >>",
               stream(b"", content),
               b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
               stream(b"/Type /XObject /Subtype /Image /ColorSpace /DeviceGray /Width 190 "
                      b"/Height 200 /BitsPerComponent 8 /Filter /FlateDecode", zlib.compress(pixels))]
    pdf = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, obj in enumerate(objects, 1):
        offsets.append(len(pdf))
        pdf += f"{i} 0 obj\n".encode() + obj + b"\nendobj\n"
    start = len(pdf)
    pdf += b"xref\n0 7\n0000000000 65535 f \n"
    for offset in offsets:
        pdf += f"{offset:010d} 00000 n \n".encode()
    pdf += f"trailer << /Size 7 /Root 1 0 R >>\nstartxref\n{start}\n%%EOF\n".encode()
    text = subprocess.check_output(["pdftotext", "-", "-"], input=pdf).strip()
    images = subprocess.check_output(["pdfimages", "-list", "-"], input=pdf).splitlines()
    check(text == label and len(text) == 28, "stamp was not extracted")
    check(len(images) == 3 and images[2].split()[2:5] == [b"image",b"190",b"200"], "raster missing")
    print("PDF: stamp chars=28, raster=190x200, area from construction=95%")


def spreadsheet(root):
    (root / "Cargo.toml").write_text("""[package]
name = "cache-probe"
version = "0.1.0"
edition = "2021"
[dependencies]
rust_xlsxwriter = "=0.105.0"
""")
    (root / "src").mkdir()
    (root / "src/main.rs").write_text('''use rust_xlsxwriter::{Workbook, XlsxError};

fn main() -> Result<(), XlsxError> {
    let mut workbook = Workbook::new();
    let sheet = workbook.add_worksheet();
    sheet.write_number(0, 0, 3.0)?;
    sheet.write_number(0, 1, 8.0)?;
    sheet.write_formula(0, 2, "=A1*B1")?;
    workbook.save("probe.xlsx")
}''')
    subprocess.run(["cargo", "run", "--quiet", "--offline"], cwd=root, check=True)
    name = "xl/worksheets/sheet1.xml"
    with zipfile.ZipFile(root / "probe.xlsx") as book:
        files = {path: book.read(path) for path in book.namelist()}
    needle = b"<f>A1*B1</f><v>0</v>"
    check(files[name].count(needle) == 1, "generator no longer writes a cached zero")
    for marker, expected in [(b"", None), (b"<v/>", ""), (b"<v>0</v>", "0"), (b"<v>999</v>", "999")]:
        out = io.BytesIO()
        xml = files[name].replace(needle, b"<f>A1*B1</f>" + marker)
        with zipfile.ZipFile(out, "w") as archive:
            for path, data in files.items():
                archive.writestr(path, xml if path == name else data)
        with zipfile.ZipFile(out) as archive:
            cell = ET.fromstring(archive.read(name)).find(".//{*}c[@r='C1']")
            check(cell.findtext("{*}f") == "A1*B1", "formula changed")
            check(cell.findtext("{*}v") == expected, "cache mismatch")
    print("XLSX: generator wrote 0, four controlled XML variants verified")


if __name__ == "__main__":
    mixed_pdf()
    with tempfile.TemporaryDirectory() as work:
        spreadsheet(Path(work))
