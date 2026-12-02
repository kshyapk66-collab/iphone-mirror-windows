"""Launcher for the PyInstaller exe — fixes 'attempted relative import with no known parent package'.

Do NOT point PyInstaller at iphone_mirror/__main__.py directly.
That file uses relative imports (from . import net, from .airplay import ...),
and as a top-level script it has no parent package, so it crashes on start.

This launcher runs the package as a module instead, exactly like
`python -m iphone_mirror`, so relative imports work.
"""
import sys

from iphone_mirror.__main__ import main

if __name__ == "__main__":
    sys.exit(main())
