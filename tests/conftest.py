"""Removes the temporary deploy diagnostic file (app/static/_diag.txt) left by an earlier version of this file."""
import os

_DIAG = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app", "static", "_diag.txt")


def pytest_sessionstart(session):
    try:
        os.remove(_DIAG)
    except OSError:
        pass
