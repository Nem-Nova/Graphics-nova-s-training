"""Download formats for different printers.

- Swell paper / PIAF: tactile.pdf, braille drawn as round dots (engine/tactile.py).
- ViewPlus and APH (Tiger, Columbia, Delta, Rogue, PixBlaster, PageBlaster): tactile-viewplus.pdf.
  ViewPlus software only embosses real braille when the braille is TEXT in one of its braille fonts
  (otherwise it treats it as a picture). So braille cells are written as North American Braille ASCII
  characters in an unembedded font named VP_BRAILLE_FONT, one character per cell at its exact position.
  Lines stay vector graphics.
- Index V5 (Basic-D, Everest-D, FanFold-D, BrailleBox): tactile-index.zip with a full page image, a
  graphics-only image (for Index Braille Tactile Graphics, where braille is added as embosser braille),
  and a BRF of all the braille on each page.

These embosser formats are built from published vendor guidance but must be confirmed on real
hardware; the font name, size and offsets are environment settings so they can be tuned without code.
"""
from __future__ import annotations
import os, subprocess, zipfile
from reportlab.lib.units import mm
from engine.tactile import BRL_ASCII, PAGE_H, CELL_PITCH, DOT_PITCH

VP_FONT = os.environ.get("VP_BRAILLE_FONT", "Braille29")
VP_SIZE = float(os.environ.get("VP_BRAILLE_SIZE", "29"))
# Where the font's glyph sits relative to our cell: baseline below the top dot row, and x shift (mm).
VP_BASELINE_MM = float(os.environ.get("VP_BASELINE_MM", str(2 * DOT_PITCH + 1.3)))
VP_X_MM = float(os.environ.get("VP_X_MM", "-0.9"))
PLACEHOLDER = "Courier"      # drawn with Courier, then renamed to VP_FONT in the PDF (see fix_viewplus_pdf)


def cell_char(mask: int) -> str:
    return BRL_ASCII[mask] if 0 <= mask < 64 else " "


def draw_braille_font(c, runs):
    """Write each braille cell as one braille-ASCII character in the ViewPlus braille font."""
    c.setFillGray(0)
    c.setFont(PLACEHOLDER, VP_SIZE)
    for x, y, cells in runs:
        for i, m in enumerate(cells):
            if m:
                c.drawString((x + i * CELL_PITCH + VP_X_MM) * mm, (PAGE_H - (y + VP_BASELINE_MM)) * mm, cell_char(m))


def fix_viewplus_pdf(path: str):
    """Point the placeholder font at the ViewPlus braille font, unembedded (as ViewPlus asks for)."""
    import pikepdf
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        desc = pdf.make_indirect(pikepdf.Dictionary(
            Type=pikepdf.Name.FontDescriptor, FontName=pikepdf.Name("/" + VP_FONT), Flags=33,
            FontBBox=[0, -250, 600, 800], ItalicAngle=0, Ascent=800, Descent=-250, CapHeight=700, StemV=80))
        done = set()
        for page in pdf.pages:
            fonts = page.obj.get("/Resources", {}).get("/Font", {})
            for _, f in fonts.items():
                if f.get("/BaseFont") == pikepdf.Name("/" + PLACEHOLDER) and f.objgen not in done:
                    f.BaseFont = pikepdf.Name("/" + VP_FONT)
                    f.Subtype = pikepdf.Name.TrueType
                    f.FirstChar = 32
                    f.LastChar = 126
                    f.Widths = pikepdf.Array([600] * 95)
                    f.FontDescriptor = desc
                    done.add(f.objgen)
        # ViewPlus and APH embossers default to 11.5 x 11 inch braille paper, and a letter-size page makes the
        # status monitor report "Invalid data" though it embosses correctly. An 11.5 x 11 page is wider than it
        # is tall, so the browser turned it sideways and shrank it to fit (PixBlaster test, Dec 2026): pages stay
        # letter size unless VP_PAGE_W_IN / VP_PAGE_H_IN are set.
        w_in = float(os.environ.get("VP_PAGE_W_IN", "8.5"))
        h_in = float(os.environ.get("VP_PAGE_H_IN", "11"))
        for page in pdf.pages:
            mb = [float(v) for v in page.obj.MediaBox]
            W, H = w_in * 72, h_in * 72
            dx, dy = (W - (mb[2] - mb[0])) / 2, (H - (mb[3] - mb[1]))
            if abs(dx) < 0.5 and abs(dy) < 0.5:
                continue
            page.contents_add(pdf.make_stream(f"q 1 0 0 1 {dx:.2f} {dy:.2f} cm".encode()), prepend=True)
            page.contents_add(pdf.make_stream(b"Q"), prepend=False)
            page.obj.MediaBox = [0, 0, W, H]
            if "/CropBox" in page.obj:
                del page.obj["/CropBox"]
        pdf.save(path)


def brf_page(runs, width=40) -> list[str]:
    """All braille on one tactile page as BRF lines, in reading order (top to bottom, left to right)."""
    lines = []
    for x, y, cells in sorted(runs, key=lambda r: (round(r[1], 1), r[0])):
        text = "".join(cell_char(m) for m in cells).rstrip()
        while len(text) > width:                     # wrap long runs at a space
            cut = text.rfind(" ", 0, width + 1)
            cut = cut if cut > 0 else width
            lines.append(text[:cut].rstrip())
            text = text[cut:].lstrip()
        if text:
            lines.append(text)
    return lines


def write_brf(pages: list[list[str]], path: str, lines_per_page=25):
    out = []
    for p in pages:
        chunk = [p[i:i + lines_per_page] for i in range(0, len(p), lines_per_page)] or [[]]
        for c in chunk:
            out.append("\r\n".join(c))
    with open(path, "w", encoding="ascii", errors="replace", newline="") as f:
        f.write("\r\n\f".join(out) + "\r\n")


INDEX_README = """Tactile graphics from Nova's Training, for Index braille embossers (Basic-D, Everest-D, FanFold-D, BrailleBox V5)

Files in this folder:
- page-01.png, page-02.png ...: each tactile page with its braille, at full size (8.5 by 11 inches, 200 dpi).
- page-01-lines.png ...: the same pages with lines and shapes only, no braille. Use these in
  Index Braille Tactile Graphics if you want the embosser to add its own braille.
- braille.brf: all the braille text on every page (titles, instructions, labels and keys), in reading order,
  one tactile page per braille page.

To emboss: open a page image in Index Braille Tactile Graphics (free for Index V5 embossers), set the
paper to 8.5 by 11 inches, and emboss. If braille made of dots from the image is hard to read on your
embosser, use the lines-only image and add the labels from braille.brf as braille text.

Questions or results to report: info@novastraining.com
"""


def make_index_zip(full_pdf: str, lines_pdf: str, brf: str, zip_path: str):
    work = os.path.join(os.path.dirname(zip_path), "index-build")
    os.makedirs(work, exist_ok=True)
    for f in os.listdir(work):
        os.remove(os.path.join(work, f))
    subprocess.run(["pdftoppm", "-r", "200", "-gray", "-png", full_pdf, os.path.join(work, "page")], check=True)
    subprocess.run(["pdftoppm", "-r", "200", "-gray", "-png", lines_pdf, os.path.join(work, "lines")], check=True)
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("README.txt", INDEX_README)
        z.write(brf, "braille.brf")
        for name in sorted(os.listdir(work)):
            n = name.split("-")[-1].split(".")[0]               # pdftoppm numbers pages 1, 01 or 001
            kind = "page" if name.startswith("page") else "lines"
            arc = f"page-{int(n):02d}.png" if kind == "page" else f"page-{int(n):02d}-lines.png"
            z.write(os.path.join(work, name), arc)
