"""Small switches the admin can flip from the dashboard (stored in DATA_DIR/settings.json)."""
import json, os
from app import config

DEFAULTS = {"prompt_cache": True, "alert_test_orders": False, "ai_model": "claude-sonnet-5-5", "gemini_thinking": "medium"}


def _path():
    return os.path.join(config.DATA_DIR, "settings.json")


def get(name):
    try:
        return json.load(open(_path())).get(name, DEFAULTS.get(name))
    except (OSError, ValueError):
        return DEFAULTS.get(name)


def set(name, value):
    try:
        data = json.load(open(_path()))
    except (OSError, ValueError):
        data = {}
    data[name] = value
    tmp = _path() + ".tmp"
    json.dump(data, open(tmp, "w"))
    os.replace(tmp, _path())
    try:
        os.chmod(_path(), 0o600)        # holds the Pushover keys
    except OSError:
        pass
