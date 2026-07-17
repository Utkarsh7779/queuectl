"""Allows `python -m queuectl`, which is also how workers are spawned."""

import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())
