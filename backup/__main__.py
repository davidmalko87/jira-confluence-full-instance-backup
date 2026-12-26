"""Enable `python -m backup` to run the CLI/menu.

Author: David Malko. Version: see backup.__version__ (history: CHANGELOG.md).
"""
import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())
