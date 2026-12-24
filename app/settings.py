"""Small switches the admin can flip from the dashboard (stored in DATA_DIR/settings.json)."""
import json, os, threading
from app import config

_lock = threading.Lock()

DEFAULTS = {"prompt_cache": True, "alert_test_orders": False, "ai_model": "gemini-4-neon", "gemini_thinking": "high"}


def _path():
    return os.path.join(config.DATA_DIR, "settings.json")


def get(name):
    try:
        return json.load(open(_path())).get(name, DEFAULTS.get(name))
    except (OSError, ValueError):
        return DEFAULTS.get(name)


def set(name, value):
    with _lock:
        try:
            data = json.load(open(_path()))
        except (OSError, ValueError):
            data = {}
        data[name] = value
        tmp = f"{_path()}.{os.getpid()}.{threading.get_ident()}.tmp"
        with open(tmp, "w") as f:
            json.dump(data, f)
        os.replace(tmp, _path())
    try:
        os.chmod(_path(), 0o600)        # holds the Pushover keys
    except OSError:
        pass
