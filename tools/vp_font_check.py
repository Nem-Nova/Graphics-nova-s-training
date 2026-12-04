"""One-page check for ViewPlus/APH embossers (PixBlaster etc.): which braille font does the driver emboss as braille?

Line 1 is written in the Braille29 font, line 2 in Braille36, and line 3 is drawn as dots (like the swell-paper file).
Each line says, in uncontracted braille, which one it is. Whichever font line embosses as real braille is the one
to set as VP_BRAILLE_FONT (with VP_BRAILLE_SIZE 29 or 36) on the server. A line in a font the driver doesn't know
comes out as print letters or a smudge of dots instead of braille.

Usage: python tools/vp_font_check.py OUT.pdf
"""
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from reportlab.pdfgen import canvas
from reportlab.lib.units import mm
import pikepdf
from engine.tactile import PAGE_W, PAGE_H, CELL_PITCH, DOT_PITCH, Page
from app.braille import text_cells
from app import formats

LINES = [("Braille29", "Courier", 29.0, "line one braille29 font"),
         ("Braille36", "Helvetica", 36.0, "line two braille36 font"),
         (None, None, None, "line three drawn dots")]


def build(out):
    c = canvas.Canvas(out, pagesize=(PAGE_W * mm, PAGE_H * mm))
    x0, y = 25.0, 30.0
    for font, placeholder, size, words in LINES:
        cells = text_cells(words, "ueb1")
        if font:
            c.setFillGray(0)
            c.setFont(placeholder, size)
            for i, m in enumerate(cells):
                if m:
                    c.drawString((x0 + i * CELL_PITCH + formats.VP_X_MM) * mm,
                                 (PAGE_H - (y + formats.VP_BASELINE_MM)) * mm, formats.cell_char(m))
        else:
            p = Page("")
            p.place_text(cells, x0, y)
            p.draw(c, "swell")
        y += 25.0
    c.showPage()
    c.save()
    with pikepdf.open(out, allow_overwriting_input=True) as pdf:
        for font, placeholder, _, _ in LINES:
            if not font:
                continue
            desc = pdf.make_indirect(pikepdf.Dictionary(
                Type=pikepdf.Name.FontDescriptor, FontName=pikepdf.Name("/" + font), Flags=33,
                FontBBox=[0, -250, 600, 800], ItalicAngle=0, Ascent=800, Descent=-250, CapHeight=700, StemV=80))
            for _, f in pdf.pages[0].obj.Resources.Font.items():
                if f.get("/BaseFont") == pikepdf.Name("/" + placeholder):
                    f.BaseFont = pikepdf.Name("/" + font)
                    f.Subtype = pikepdf.Name.TrueType
                    f.FirstChar, f.LastChar = 32, 126
                    f.Widths = pikepdf.Array([600] * 95)
                    f.FontDescriptor = desc
        pdf.save(out)


if __name__ == "__main__":
    build(sys.argv[1] if len(sys.argv) > 1 else "viewplus-font-check.pdf")
