"""Small deterministic OOXML packages, no input files or reused Office metadata."""

from tests.fixtures.ooxml import workbook

# A/B are references. D is an unrelated canary. Only C is a target.
CASES = {
    "clean": [(2, 3, "<v>0</v>"), (3, 5, "<f>A2*B2</f><v>15</v>")],
    "review": [(3, 7, "<f>A1*B1</f>"), (2, 9, "<f>A2+B2</f><v>99</v>")],
    "limits": [(1, 2, ""), (3, 4, "<f>A2+B2</f><v/>"), (1, 0, "<v>#DIV/0!</v>"),
               (3, 2, "<f>A4-B4</f>"), (2, 3, "<f>A5*B5</f>"), (2, 5, "<f>A6+B6</f>"),
               (1, 5, "<f>A7*B7</f>"), (4, 3, "<v>bad</v>")],
}


def book(name):
    rows = []
    for n, (x, y, inner) in enumerate(CASES[name], 1):
        visibility = ' hidden="1"' if n == 5 else ""
        kind = ' t="e"' if "#DIV" in inner else ""
        rows.append(f'<row r="{n}"{visibility}><c r="A{n}"><v>{x}</v></c>'
                    f'<c r="B{n}"><v>{y}</v></c><c r="C{n}"{kind}>{inner}</c>'
                    f'<c r="D{n}"><v>8675309</v></c></row>')
    return workbook(rows)
