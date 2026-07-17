"""queuectl_web - a thin HTTP layer + dashboard over the queuectl core.

This package imports `queuectl` and calls it. It owns no queue logic, no SQL,
and no retry math. If you find yourself writing any of those here, they belong
in `queuectl/store.py` instead.
"""

__version__ = "1.0.0"
