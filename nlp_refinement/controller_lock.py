"""One user-invoked scheduler per owner-local state directory."""
from contextlib import contextmanager
import fcntl
import os
import stat


class ControllerAlreadyRunning(RuntimeError):
    pass


@contextmanager
def exclusive(state):
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    if state.stat().st_uid != os.getuid() or stat.S_IMODE(state.stat().st_mode) & 0o077:
        raise PermissionError("state directory must be owner-only")
    fd = os.open(state / "controller.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ControllerAlreadyRunning("CONTROLLER_ALREADY_RUNNING") from error
        yield
    finally:
        os.close(fd)
