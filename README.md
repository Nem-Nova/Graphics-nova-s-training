# Nova's Training – Tactile Graphics Service

AI-assisted conversion of images, charts and worksheets into tactile graphics
(swell paper / embosser ready PDFs) with real braille labels.
Order site (planned): https://graphics.novastraining.com

## What works (tested Dec 2026)
- `engine/tactile.py` – renderer: raised lines, braille labels at Library of Congress
  cell geometry, automatic label placement with 3.2 mm clearance, key fallback, QA checks.
- `engine/worksheet.py` – digital (vector) worksheet PDFs: exact geometry extracted.
- `engine/scan_worksheet.py` – scanned/photographed worksheets: AI reading + ink line
  fitting, tilt correction, right-angle constraint. Scored within 0.45° of the original.
- `engine/verify.py` – independent check: reads braille back off the rendered page.
- `mathcat-cli/` – Nemeth and UEB math braille via MathCAT (`cargo build --release`;
  copy MathCAT's `Rules` folder next to the binary).

## Braille codes offered
UEB contracted, UEB uncontracted (liblouis); math in UEB or Nemeth (MathCAT).

## Still to build
Order site (upload, proof/approve, PayPal, download), Claude API vision step,
NVDA-friendly order dashboard, embosser (ViewPlus braille font) output mode.
