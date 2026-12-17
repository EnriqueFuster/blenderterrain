"""Open map links using the system's default browser."""

from __future__ import annotations

import os
import sys
import webbrowser


def open_browser(url: str) -> None:
    """Launch the browser without requiring an existing browser window."""
    if sys.platform == "win32":
        # Open the HTTP protocol association, letting Windows choose the browser.
        # Unlike Blender's URL operator, let launch errors reach the caller.
        os.startfile(url, "open")
    elif not webbrowser.open_new_tab(url):
        raise RuntimeError("Could not launch the default browser")
