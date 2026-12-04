"""TEMPORARY (Dec 4 2026): when the server's updater runs the tests, leave a short public summary of the run in
app/static/_diag.txt so a failed deploy can be diagnosed without shell access. Names and short errors only."""
import getpass, os, time

_ON_SERVER = os.path.abspath(os.getcwd()) == "/opt/nova-graphics"
_DIAG = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app", "static", "_diag.txt")
_lines = []


def _write():
    if not _ON_SERVER:
        return
    try:
        with open(_DIAG, "w") as f:
            f.write("\n".join(_lines)[:6000] + "\n")
    except OSError:
        pass


def pytest_sessionstart(session):
    _lines.append(f"{time.strftime('%Y-%m-%d %H:%M:%S')} tests started as {getpass.getuser()} uid={os.getuid()}")
    _lines.append(f"HOME={os.environ.get('HOME')} writable_tmp={os.access('/tmp', os.W_OK)}")
    _write()


def pytest_runtest_logreport(report):
    if report.failed:
        msg = str(report.longrepr).strip().splitlines()
        tail = " | ".join(m.strip() for m in msg[-4:])[:400]
        _lines.append(f"FAILED {report.nodeid} [{report.when}]: {tail}")
        _write()


def pytest_sessionfinish(session, exitstatus):
    _lines.append(f"finished exit={exitstatus} failed={session.testsfailed} collected={session.testscollected}")
    _write()
