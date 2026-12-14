"""Calendar conversion and a synthetic text-layer PDF in the schedule geometry."""

from datetime import date

import jdatetime
import pytest

from app.pdf.extract import parse_pdf


class TestJalaliConversion:
    def test_16_aban_1405_is_saturday(self):
        g = jdatetime.date(1405, 8, 16).togregorian()
        assert g == date(2026, 11, 7)
        assert g.weekday() == 5

    def test_22_aban_1405_is_friday(self):
        g = jdatetime.date(1405, 8, 22).togregorian()
        assert g == date(2026, 11, 13)
        assert g.weekday() == 4

    def test_week_spans_seven_consecutive_days(self):
        a = jdatetime.date(1405, 8, 16).togregorian()
        b = jdatetime.date(1405, 8, 22).togregorian()
        assert (b - a).days == 6


def _stream(content: bytes) -> bytes:
    return b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream"


@pytest.fixture
def synthetic_week_pdf(tmp_path):
    """Create a PDF using only standard-library bytes and a synthetic date grid.

    Font F2's ToUnicode map makes the four glyph slots extract as the
    visual-order Persian month. No fonts or documents from a student's PDF.
    """
    cmap = b"""/CIDInit /ProcSet findresource begin
12 dict begin begincmap
/CMapName /SyntheticMonth def
/CMapType 2 def
1 begincodespacerange
<00> <FF>
endcodespacerange
4 beginbfchar
<61> <0646>
<62> <0627>
<63> <0628>
<64> <0622>
endbfchar
endcmap
CMapName currentdict /CMap defineresource pop
end end"""
    commands = [f"77 {512 - 60 * i} m 961 {512 - 60 * i} l S" for i in range(8)]
    for i in range(7):
        y = 493 - 60 * i
        commands.extend(
            [
                f"BT /F1 9 Tf 900 {y} Td (1405) Tj ET",
                f"BT /F2 9 Tf 930 {y} Td (abcd) Tj ET",
                f"BT /F1 9 Tf 955 {y} Td ({23 + i}) Tj ET",
            ]
        )
    objects = (
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 1008 612] "
        b"/Resources << /Font << /F1 4 0 R /F2 5 0 R >> >> /Contents 7 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /ToUnicode 6 0 R >>",
        _stream(cmap),
        _stream("\n".join(commands).encode("ascii")),
    )
    raw = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, body in enumerate(objects, 1):
        offsets.append(len(raw))
        raw.extend(f"{i} 0 obj\n".encode("ascii") + body + b"\nendobj\n")
    xref = len(raw)
    raw.extend(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode("ascii"))
    raw.extend("".join(f"{offset:010d} 00000 n \n" for offset in offsets).encode("ascii"))
    raw.extend(
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode("ascii")
    )
    path = tmp_path / "synthetic-week.pdf"
    path.write_bytes(raw)
    return path


def test_synthetic_pdf_week_dates(synthetic_week_pdf):
    week = parse_pdf(str(synthetic_week_pdf))
    assert week.j_start == "1405/08/23"
    assert week.j_end == "1405/08/29"
    assert [d.date_jalali for d in week.days] == [f"1405/08/{d:02d}" for d in range(23, 30)]


def test_synthetic_pdf_starts_on_saturday(synthetic_week_pdf):
    week = parse_pdf(str(synthetic_week_pdf))
    actual = jdatetime.date(*map(int, week.days[0].date_jalali.split("/"))).togregorian()
    assert actual == date(2026, 11, 14)
    assert actual.weekday() == 5
