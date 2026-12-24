"""One generated image in an Office cell. No file input or external labels."""
from base64 import b64encode
from io import BytesIO

from PIL import Image, ImageDraw, ImageFont

from experiments.hybrid.books import workbook

LINES = ["Кирпич 0,8", "0007", "12 345,67", "Сумма 150", "1,05", "№ 28", "8,08", ""]
REGIONS = [[32, 24+90*i, 472, 104+90*i] for i in range(len(LINES))]


def fixture():
    image = Image.new("RGB", (580, 760), "white")
    draw = ImageDraw.Draw(image)
    for i, (rect, text) in enumerate(zip(REGIONS, LINES, strict=True)):
        size = [42, 44, 38, 40, 22, 32, 15, 30][i]
        font = ImageFont.truetype("DejaVuSans.ttf", size)
        draw.text((rect[0]+16, rect[1]+10), text, font=font, fill="black")
        draw.text((485, rect[1]+8), "99", font=font, fill="black")
    buf = BytesIO()
    image.save(buf, format="PNG")
    png = buf.getvalue()
    encoded = b64encode(png).decode()
    data = workbook([f'<row r="1"><c r="A1" t="inlineStr"><is><t>{encoded}</t></is></c></row>'])
    return data, png
