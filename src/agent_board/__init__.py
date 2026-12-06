"""Local authenticated project message board and stdio MCP bridge."""

import os

__version__ = "0.2.0"


def runtime_version():
    return {
        "version": __version__,
        "release": os.environ.get("AMB_RELEASE") or "dev",
    }
