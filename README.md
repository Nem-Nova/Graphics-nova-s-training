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

## Order site (app/)
- Upload pictures or PDFs (JPG, PNG, HEIC, PDF; up to 10 pages), say what the reader needs, choose
  the braille code for words (UEB grade 1 or 2) and math (UEB or Nemeth).
- The AI step (`app/ai.py`, Claude API) reads each page into a tactile plan; `app/convert.py`
  snaps lines to the real ink, straightens tilt and lays out the pages.
- Proof page with previews and a plain-language description; up to 3 revision requests.
- Pay with PayPal ($6 first page, $4 each additional) or a page pack (10 for $40, 25 for $90).
  Pages that can't be made tactile are never charged.
- Download after payment. Admin dashboard at /admin (orders, revenue, packs for purchase orders).
- Accessible: labelled fields, fieldsets, error summary with focus, polite status updates.
  axe-core (WCAG 2.2 AA + best practices): 0 violations on every page state.

## Tests
`python3 -m pytest -q tests/` - full order flow with stand-ins for the Claude API and PayPal
(validation, revisions, PayPal amount checks, page packs, admin, pricing, braille read-back).

## Deploy (Linode)
1. Clone to `/opt/nova-graphics`, then `sudo bash deploy/setup.sh`
   (installs packages, builds the math helper, systemd service on port 8010, nginx, HTTPS).
2. Secrets, typed into a hidden prompt (no editor):
   `sudo /opt/nova-graphics/deploy/set-secret.sh ANTHROPIC_API_KEY` (also PAYPAL_CLIENT_ID,
   PAYPAL_SECRET, ADMIN_PASSWORD). Starts in PayPal sandbox; set PAYPAL_ENV=live to take real payments.
3. Later updates: `sudo bash /opt/nova-graphics/deploy/update.sh`
