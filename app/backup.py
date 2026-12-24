"""Nightly backups of everything that can't be rebuilt: the database (orders, payments, page packs, discounts,
settings in the database), settings.json (Gemini and Pushover keys) and admin_auth.json.

Each night a consistent copy is made with SQLite's backup API (safe while the site runs), checked with
integrity_check, packed into one .tar.gz and kept in DATA_DIR/backups for 14 days. If off-site storage is set up
on the admin page (any S3-compatible bucket, such as Linode Object Storage), the file is also encrypted and
uploaded there. The admin page can download the newest backup at any time.

Uploaded pictures and finished tactile files are not backed up: they are deleted on a schedule anyway
(see retention.py), and the database records what each customer bought.
"""
from __future__ import annotations
import datetime, hashlib, hmac, io, json, logging, os, sqlite3, tarfile, threading, time, urllib.parse

from app import config, settings

log = logging.getLogger("backup")
KEEP = 14
_lock = threading.Lock()
_started = False


def folder() -> str:
    d = os.path.join(config.DATA_DIR, "backups")
    os.makedirs(d, mode=0o700, exist_ok=True)
    return d


def files() -> list[str]:
    try:
        return sorted((f for f in os.listdir(folder()) if f.startswith("nova-graphics-") and f.endswith(".tar.gz")),
                      reverse=True)
    except OSError:
        return []


def latest_path() -> str | None:
    f = files()
    return os.path.join(folder(), f[0]) if f else None


def run(reason: str = "nightly") -> dict:
    """Make one backup now. Returns a summary; never raises."""
    with _lock:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        out = os.path.join(folder(), f"nova-graphics-{stamp}.tar.gz")
        tmpdb = os.path.join(folder(), f".db-{stamp}.sqlite")
        try:
            src = sqlite3.connect(os.path.join(config.DATA_DIR, "graphics.db"), timeout=30)
            dst = sqlite3.connect(tmpdb)
            with dst:
                src.backup(dst)
            ok = dst.execute("PRAGMA integrity_check").fetchone()[0]
            dst.close()
            src.close()
            if ok != "ok":
                raise RuntimeError(f"integrity check on the copy said: {ok}")
            with tarfile.open(out + ".part", "w:gz") as tar:
                tar.add(tmpdb, arcname="graphics.db")
                for name in ("settings.json", "admin_auth.json"):
                    p = os.path.join(config.DATA_DIR, name)
                    if os.path.exists(p):
                        tar.add(p, arcname=name)
            os.chmod(out + ".part", 0o600)
            os.replace(out + ".part", out)
            for old in files()[KEEP:]:
                os.remove(os.path.join(folder(), old))
            result = {"ok": True, "file": os.path.basename(out), "bytes": os.path.getsize(out), "at": time.time()}
            settings.set("backup_last", result)
        except Exception as e:
            log.exception("backup failed")
            result = {"ok": False, "error": f"{type(e).__name__}: {e}"[:300], "at": time.time()}
            settings.set("backup_last_error", result)
            _alert(f"The nightly backup failed: {result['error']}")
            return result
        finally:
            for p in (tmpdb, out + ".part"):
                try:
                    os.remove(p)
                except OSError:
                    pass
        if offsite_ready():
            up = upload(out)
            settings.set("backup_offsite_last", up)
            if not up.get("ok"):
                _alert(f"The backup was made but couldn't be copied off the server: {up.get('error')}")
            result["offsite"] = up
        return result


def _alert(text):
    try:
        from app import notify
        notify.send("failed", text, title="Backup problem")
    except Exception:
        log.exception("couldn't send the backup alert")


def health() -> str:
    last = settings.get("backup_last") or {}
    if not last:
        return "not set up yet" if not files() else "ok"
    if time.time() - (last.get("at") or 0) > 36 * 3600:
        return "late"
    if offsite_ready():
        up = settings.get("backup_offsite_last") or {}
        if not up.get("ok") or time.time() - (up.get("at") or 0) > 36 * 3600:
            return "off-site copy late"
    return "ok"


def status() -> dict:
    return {"last": settings.get("backup_last") or {}, "last_error": settings.get("backup_last_error") or {},
            "offsite": settings.get("backup_offsite_last") or {}, "offsite_ready": offsite_ready(),
            "files": files()[:KEEP], "health": health(),
            "bucket": (settings.get("backup_s3") or {}).get("bucket", ""),
            "endpoint": (settings.get("backup_s3") or {}).get("endpoint", "")}


def deploy_status() -> dict:
    try:
        return json.load(open(os.path.join(config.DATA_DIR, "deploy-status.json")))
    except (OSError, ValueError):
        return {}


def check_deploy():
    """Tell the owner once when an update was held back (tests failed) or rolled back."""
    st = deploy_status()
    if st and st.get("result") != "live" and not st.get("alerted"):
        _alert(f"A site update ({(st.get('commit') or '')[:7]}) was not put live: {st.get('result')}. "
               "The site keeps running the previous version. Ask Claude Code to look at the update log.")
        st["alerted"] = True
        try:
            json.dump(st, open(os.path.join(config.DATA_DIR, "deploy-status.json"), "w"))
        except OSError:
            pass


def _loop():
    time.sleep(120)                          # let the site finish starting
    while True:
        try:
            check_deploy()
        except Exception:
            log.exception("deploy check")
        try:
            last = (settings.get("backup_last") or {}).get("at") or 0
            hour = int(time.strftime("%H"))
            if time.time() - last > 26 * 3600 or (time.time() - last > 20 * 3600 and 2 <= hour <= 5):
                run()
        except Exception:
            log.exception("backup loop")
        time.sleep(1800)


def start():
    global _started
    if _started or os.environ.get("NOVA_NO_BACKUP_THREAD"):
        return
    _started = True
    threading.Thread(target=_loop, daemon=True, name="backup").start()


# ------------------------------------------------------------------ off-site copy (S3-compatible, encrypted)
def offsite_ready() -> bool:
    s3 = settings.get("backup_s3") or {}
    return all(s3.get(k) for k in ("endpoint", "bucket", "key_id", "secret")) and bool(settings.get("backup_enc_key"))


def encryption_key() -> str:
    """The key that encrypts off-site copies. Made once; the owner keeps a copy in their password manager,
    because without it an off-site backup can't be opened."""
    k = settings.get("backup_enc_key")
    if not k:
        from cryptography.fernet import Fernet
        k = Fernet.generate_key().decode()
        settings.set("backup_enc_key", k)
    return k


def _sign(key, msg):
    return hmac.new(key, msg.encode(), hashlib.sha256).digest()


def _s3_put(s3: dict, name: str, data: bytes):
    """One PUT with AWS Signature V4 (works with Linode, Backblaze B2, Wasabi, AWS and others)."""
    import httpx
    endpoint = s3["endpoint"].rstrip("/")
    if not endpoint.startswith("https://"):
        endpoint = "https://" + endpoint
    host = urllib.parse.urlsplit(endpoint).hostname
    region = s3.get("region") or (host.split(".")[0] if host and "linodeobjects" in host else "us-east-1")
    path = f"/{s3['bucket']}/{urllib.parse.quote(name)}"
    now = datetime.datetime.now(datetime.timezone.utc)
    amz, day = now.strftime("%Y%m%dT%H%M%SZ"), now.strftime("%Y%m%d")
    payload = hashlib.sha256(data).hexdigest()
    headers = {"host": host, "x-amz-content-sha256": payload, "x-amz-date": amz}
    signed = ";".join(sorted(headers))
    canonical = "\n".join(["PUT", path, "", "".join(f"{k}:{headers[k]}\n" for k in sorted(headers)), signed, payload])
    scope = f"{day}/{region}/s3/aws4_request"
    to_sign = "\n".join(["AWS4-HMAC-SHA256", amz, scope, hashlib.sha256(canonical.encode()).hexdigest()])
    k = _sign(("AWS4" + s3["secret"]).encode(), day)
    for part in (region, "s3", "aws4_request"):
        k = _sign(k, part)
    sig = hmac.new(k, to_sign.encode(), hashlib.sha256).hexdigest()
    headers["authorization"] = (f"AWS4-HMAC-SHA256 Credential={s3['key_id']}/{scope}, SignedHeaders={signed}, "
                                f"Signature={sig}")
    r = httpx.put(endpoint + path, content=data, headers=headers, timeout=120)
    if r.status_code >= 300:
        raise RuntimeError(f"storage said {r.status_code}: {r.text[:200]}")


def upload(path: str) -> dict:
    try:
        from cryptography.fernet import Fernet
        data = Fernet(encryption_key().encode()).encrypt(open(path, "rb").read())
        name = os.path.basename(path) + ".enc"
        _s3_put(settings.get("backup_s3") or {}, name, data)
        return {"ok": True, "at": time.time(), "file": name}
    except Exception as e:
        log.exception("off-site upload failed")
        return {"ok": False, "at": time.time(), "error": f"{type(e).__name__}: {e}"[:300]}


def decrypt(enc_path: str, key: str, out_path: str):
    """For a restore: turn an off-site .enc file back into the .tar.gz (see RUNBOOK.md, Restore)."""
    from cryptography.fernet import Fernet
    open(out_path, "wb").write(Fernet(key.encode()).decrypt(open(enc_path, "rb").read()))


def restore(tar_path: str, data_dir: str):
    """Unpack a backup into a data folder (the service must be stopped). Used by deploy/restore.sh."""
    with tarfile.open(tar_path) as tar:
        for m in tar.getmembers():
            if m.name not in ("graphics.db", "settings.json", "admin_auth.json") or not m.isfile():
                raise RuntimeError(f"unexpected file in backup: {m.name}")
        for name in ("graphics.db-wal", "graphics.db-shm"):      # an old journal must never be replayed onto it
            try:
                os.remove(os.path.join(data_dir, name))
            except OSError:
                pass
        tar.extractall(data_dir, filter="data")
