"""A shared monotonic deadline for a single campus Wi-Fi recovery window."""
from contextlib import contextmanager
from contextvars import ContextVar
import time


class CampusDeadlineExpired(TimeoutError):
    """This recovery may no longer start a network operation."""


_deadline = ContextVar("campus_deadline", default=None)


@contextmanager
def campus_deadline(expires_at, clock=time.monotonic):
    token = _deadline.set((expires_at, clock))
    try:
        yield
    finally:
        _deadline.reset(token)


def seconds_left():
    current = _deadline.get()
    return None if current is None else max(0.0, current[0] - current[1]())


def operation_timeout(maximum, *, reserve=0):
    left = seconds_left()
    if left is None:
        return maximum
    if left <= reserve + 0.05:
        raise CampusDeadlineExpired("校园网恢复时间已用完")
    return min(maximum, left - reserve)


def expired():
    left = seconds_left()
    return left is not None and left <= 0.05


def bounded_wait(wait, seconds):
    try:
        duration = operation_timeout(seconds)
    except CampusDeadlineExpired:
        return True
    return wait(duration)
