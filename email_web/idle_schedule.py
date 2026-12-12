"""Group idle recovery reads into shared windows without delaying live work."""
import time


def idle_recovery_delay(maximum, now=None):
    """Align fallback checks across worker processes and the notification loop.

    User wake events and known delivery deadlines take precedence. Only empty
    queue checks are batched, leaving a query-free interval for scale-to-zero.
    """
    now = time.time() if now is None else now
    maximum = max(1.0, float(maximum))
    return max(1.0, maximum - now % maximum)
