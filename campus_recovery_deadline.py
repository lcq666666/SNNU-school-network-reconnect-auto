"""A shared monotonic deadline for a single campus Wi-Fi recovery window."""
from contextlib import contextmanager
from contextvars import ContextVar
import time
from queue import Empty, Queue
from threading import Lock, Thread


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


_ocr_worker = Lock()


def bounded_ocr(recognize, image):
    """Only the pure image computation may continue after the caller times out."""
    remaining = seconds_left()
    if remaining is None:
        return recognize(image)
    timeout = operation_timeout(remaining)
    if not _ocr_worker.acquire(blocking=False):
        raise CampusDeadlineExpired("上一轮验证码识别仍在结束")
    output = Queue(maxsize=1)

    def compute():
        try:
            output.put((True, recognize(image)))
        except Exception as exc:
            output.put((False, exc))
        finally:
            _ocr_worker.release()

    try:
        Thread(target=compute, daemon=True, name="campus-captcha-ocr").start()
    except Exception:
        _ocr_worker.release()
        raise
    try:
        ok, value = output.get(timeout=timeout)
    except Empty as exc:
        raise CampusDeadlineExpired("验证码识别未能在恢复时限内完成") from exc
    operation_timeout(1)
    if not ok:
        raise value
    return value
