# Nova Graphics runbook

For whoever maintains graphics.novastraining.com next (a person, a new Claude chat, or Claude Code on the server).
Nem is blind and uses NVDA. He does not want to run command-line steps himself: do server work for him
(Claude Code on the server), give him at most one copy-paste command, and never ask him to paste secrets into chat.

## What it is

A paid service of Nova's Training (Nem Novakovic). Customers upload a worksheet, photo or PDF; an AI reads it
(Google Gemini by default, Anthropic Claude as the alternative; the admin chooses on the overview page and saves
the Gemini key on /admin/gemini);
the app redraws it as a tactile graphic with UEB or Nemeth braille labels and returns a print-ready PDF for swell
paper or an embosser. Free proof first, then pay with PayPal or a page pack. Pricing: $6 first page, $4 each
additional page, 10-page pack $40, 25-page pack $90 (app/config.py).

## Where things live

- Code: GitHub `Nem-Nova/Graphics-nova-s-training` (branch `main`).
- Server: Nem's Linode (same box as High Card Room; do not touch anything belonging to hcroom.com).
  App in `/opt/nova-graphics`, systemd service `nova-graphics` (port 8010), nginx site
  `/etc/nginx/sites-available/graphics.novastraining.com`, HTTPS by certbot.
- Settings and secrets: `/etc/nova-graphics.env`. Change one with
  `sudo /opt/nova-graphics/deploy/set-secret.sh NAME` (hidden prompt, restarts the app).
  Keys: ANTHROPIC_API_KEY, CLAUDE_MODEL, PAYPAL_ENV (sandbox|live), PAYPAL_CLIENT_ID, PAYPAL_SECRET,
  ADMIN_USER, ADMIN_PASSWORD, TEST_EMAIL, NOTIFY_EMAIL.
- Data: SQLite database and order files in the app's DATA_DIR (see the env file).
- Admin page: https://graphics.novastraining.com/admin (sign in: ADMIN_USER, default "nem", and ADMIN_PASSWORD).
  Orders, give a pack, mailed-copy demand, Claude costs, email status. Each order links to
  /admin/order/<id>: details, error, Claude's raw reply (raw-N.json) and cleaned plan (scene-N.json) for every
  page, uploaded pages, all output files, payments, Convert again. Failure alert emails link straight there.
- Partly converted orders: if any page is skipped, the customer must choose "continue without those pages"
  or "cancel" before payment is allowed (orders.skipped, orders.partial_ok).
- Health: https://graphics.novastraining.com/healthz answers 503 (with "problems") when the database, converter,
  AI service, disk or backups need attention. Point an uptime monitor at it.
- Live PayPal keys, test mode and the test inbox are switched on the admin pages (/admin/paypal, overview
  "Ready for real customers"). Keys saved there win over the env file.

## How updates go live

Push to `main`. Every 5 minutes `nova-graphics-update.timer` runs the fixed copy of `deploy/update.sh` in
`/usr/local/sbin/nova-graphics-update` (re-install it with `sudo bash deploy/upgrade-2027.sh` after changing
update.sh). It checks the new commit out in a separate worktree (`/opt/nova-graphics/.stage`) with its own venv
and runs the full test suite there, so untested code is never live. If tests pass it backs up the database
(`DATA_DIR/backups/pre-update-*.db`, last 3), waits for no conversion to be running, switches the live folder,
restarts and checks /healthz (database and converter). A failed test run or a failed health check is recorded in
`DATA_DIR/deploy-status.json`, shown on the admin overview and sent as one phone alert; the live site keeps the
previous version. Log: `/var/log/nova-graphics-update.log` (rotated weekly), failing test output:
`/tmp/nova-graphics-tests.log`. Always run `python -m pytest -q` before pushing. Do not use `sudo bash
deploy/update.sh` by hand: it would run repo code as root.

## Backups and restore

- Every night the site makes `DATA_DIR/backups/nova-graphics-<time>.tar.gz` (database via SQLite's backup API,
  checked with integrity_check, plus settings.json and admin_auth.json), keeps 14, and if off-site storage is
  set on /admin/backups also uploads an encrypted copy (`.enc`) to that S3-compatible bucket. The admin page can
  back up now and download the newest file. /healthz reports "late" after 36 hours without a backup.
- Uploaded pictures and output files are not backed up (they are deleted on a schedule anyway).
- Restore: `sudo bash /opt/nova-graphics/deploy/restore.sh <file.tar.gz>` or, for an off-site copy,
  `sudo bash /opt/nova-graphics/deploy/restore.sh <file.tar.gz.enc> <encryption key from /admin/backups>`.
  It stops the site, moves the current data aside (never deletes it), restores, checks integrity, restarts.
- Rebuilding the whole server: new Linode, then `deploy/setup.sh` (see README), restore the newest backup,
  re-enter secrets with set-secret.sh, run `deploy/upgrade-2027.sh`. Linode Backups (Linode's own snapshots)
  are a second layer and are switched on in the Linode web page.

## How it works (code map)

- `app/main.py` web routes (FastAPI + Jinja templates in `app/templates`, styles `app/static/style.css`).
- `app/jobs.py` background worker: per page, `ai.read_page` (Claude, forced to fill `submit_tactile_plan`
  through tool use; note: the current model rejects forced tool_choice, so it's `auto` plus one retry),
  then `convert.refine_scene` (OpenCV line fitting) and `convert.build_pdf` (layout + braille).
- `app/braille.py` liblouis for text, MathCAT (`mathcat-cli`) for UEB and Nemeth math.
- `engine/tactile.py` page renderer: LoC braille spacing, labels kept 3.2 mm from lines, leader lines or a key.
- `app/paypal.py` PayPal Orders v2 (create, redirect, capture; amount and order id checked server-side).
- `app/mailer.py` + `app/emails.py` email. All mail is queued in the `outbox` table. A Code Snippets snippet on
  novastraining.com ("Nova Graphics mail relay", source in `deploy/wp-notify-snippet.php`) fetches the outbox
  every 5 minutes and sends with WordPress mail from info@novastraining.com. WordPress.com blocks requests
  from servers, so WordPress pulls; don't try to push to WordPress.
- `engine/textures.py` area textures (BANA): palette solid/dots/horizontal/vertical/diagonal/diagonal_wide/grid,
  max 5 per figure (3 for artwork), 1.6 mm break from lines, 3.2 mm around braille, areas under 1/4 sq in not
  textured, key samples 1 x 1/2 inch listed first. Claude picks textures per shape (`texture`, `texture_meaning`);
  `app/ai.py` enforces the limits. VP_TEXTURE_GRAY (default 0.45) makes ViewPlus emboss textures lower.
- `app/formats.py` download formats. Every order gets: `tactile.pdf` (swell paper, braille as dots),
  `tactile-viewplus.pdf` (ViewPlus/APH: braille as text in an unembedded braille font so Tiger software embosses
  real cells; open in Tiger Designer), `tactile-index.zip` (Index V5: page images, lines-only images, BRF, README),
  `tactile.brf` (all braille text). Embosser formats are untested on hardware as of Dec 2026. Tuning without code,
  in `/etc/nova-graphics.env`: VP_BRAILLE_FONT (default Braille29; newer TSS uses Braille36), VP_BRAILLE_SIZE
  (29; 36 for Braille36), VP_BASELINE_MM and VP_X_MM (glyph position relative to our cell). Only new orders pick
  up changes; use "Convert again" on admin to rebuild an old one.
- Test mode: orders from TEST_EMAIL can download without paying and show debug details. Remove TEST_EMAIL at launch.

## Common problems

- **Orders fail ("Something went wrong")**: open the order on the admin page as the test email, or read `error`
  in the database. Claude API errors are recorded with their full message. Fix, push, then "Convert again" on admin.
- **Emails stop**: check /healthz. If WordPress hasn't checked in, check the snippet is active in WordPress
  admin > Snippets, and https://novastraining.com/?rest_route=/nova/v1/status for its last error. To re-pair, delete
  `wp_relay.keyhash` in DATA_DIR and the WordPress option `nova_relay_key` (WP-CLI or deactivate the snippet).
- **Uploads over ~30 MB rejected (413)**: nginx `client_max_body_size`; update.sh syncs it from
  `deploy/nginx-graphics.conf`.
- **Braille or layout wrong**: add the page as a test fixture, reproduce with `build_pdf`, fix in `app/convert.py`
  or `engine/tactile.py`. Never shrink figures or braille to fit; split across pages instead.
- **Customer says their file was refused**: the message says why. Refused on purpose: damaged or password-
  protected PDFs, blank pictures, pictures under 100 px, strips longer than 12:1, and pictures over 80 megapixels
  (memory safety). Blank PDF pages are skipped and not charged. Limits are in `normalise_picture` and
  `_save_upload_pages` in `app/main.py`.
- **Braille languages**: `LANGUAGES` in `app/braille.py` lists about 60 codes, all 6-dot liblouis tables (installed by
  the `liblouis-data` package). Characters the chosen code can't write are left out with a note; a page that is mostly
  such text is declined without charge, with advice to pick that language. The AI never translates unless the
  customer's purpose asks. Tables left out because they need 8 dots: Japanese, Romanian, Bulgarian, Lithuanian,
  Estonian, Icelandic.
- **Proof watermark**: previews get the logo (`app/static/logo.png`) plus PROOF tiled faintly (`watermark` in
  `app/convert.py`). Downloads are never watermarked.
- **Email look**: `emails.to_html` wraps every plain-text email with the logo; the WordPress snippet sends that HTML
  with the plain text as the alternative. Edit the snippet only through WordPress > Snippets (id 6).
- **Testing changes against real material**: `tools/fuzz_scenes.py` (damaged AI plans) and `cmp.py`-style re-renders of saved
  `scene-N.json` files from the admin order page let you check layout changes without paying for AI readings.
- **PayPal**: sandbox only accepts PayPal's fake sandbox accounts (developer.paypal.com > Testing Tools >
  Sandbox Accounts). Real accounts fail there by design.

## Going live checklist

The admin overview's "Ready for real customers" list must say yes on every line.
1. Live PayPal app (developer.paypal.com, Apps and Credentials, Live tab, business account); paste its Client ID
   and Secret on /admin/paypal, then switch to live there.
2. Turn test mode off and stop skipping the test inbox on the admin overview.
3. Gemini key on a Google project with billing on (paid tier); budget alert in Google Cloud Billing.
4. Off-site backups set on /admin/backups; encryption key saved in Nem's password manager.
5. One real $6 order, then refund it from the admin order page.
6. Add the page to the novastraining.com menu and Services page; submit to Google Search Console.

## Security (December 2026)
- **Updates no longer run as root.** The 5-minute updater is a fixed copy at `/usr/local/sbin/nova-graphics-update`.
  It installs and tests new code as the repo owner and only restarts the service as root. Changing the updater, the
  firewall or anything else root-level now needs someone on the server (`sudo bash /opt/nova-graphics/deploy/harden.sh`
  re-runs the hardening; `sudo install -m 700 deploy/update.sh /usr/local/sbin/nova-graphics-update` refreshes the updater).
- **Server hardening** (`deploy/harden.sh`, run once): firewall allows only SSH, web (80, 443); fail2ban bans repeated
  SSH failures and repeated admin password failures; security updates install automatically (no automatic reboot);
  kernel network hardening; journal capped at 30 days; nginx rate limits and query-free logs for this site; the
  order site runs in a systemd sandbox that can only write its data folder. Full report: `/root/hardening-report.txt`.
  Summary: the admin page and https://graphics.novastraining.com/healthz.
- **App protections**: strict browser security headers, cross-site form posts refused, admin lockout (8 tries / 15 min
  plus fail2ban), guessing limits on order links and pack codes, upload burst limits, private pages not cached or
  indexed, order keys stripped from logs, test mode only with the secret test key (`TEST_KEY_HASH`).
- **Personal data** is deleted on the schedule in `app/retention.py`, which the privacy page (/privacy) promises.
  Change both together.
- **If you're locked out by fail2ban**: wait an hour, or from the Linode web console: `sudo fail2ban-client unban --all`.

## High Card Room after the December 2026 hardening (same server)
The firewall now allows only SSH, 80 and 443. It closed public port 9000 (most likely the hcroom GitHub webhook
listener for auto-deploy), so hcroom no longer auto-deploys on push. Two ways to restore it (in Claude Code on the server):
- Better: proxy the webhook through nginx over HTTPS, e.g. a `location /hooks/` in the hcroom nginx site that
  `proxy_pass`es to `127.0.0.1:9000`, then change the webhook URL in GitHub to `https://hcroom.com/hooks/...`.
  Keep the webhook secret check in the listener.
- Quick: `sudo ufw allow 9000/tcp` (re-opens it to everyone; the listener must verify GitHub's signature).
Everything else hcroom uses (the site, Socket.IO over 443) was checked and works.
