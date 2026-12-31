"""Web mode: the same backend, run on a server for one owner who uses it from a phone.

Switched on by PARCEL_TOOLS_WEB=1. Without it nothing here changes how the desktop app behaves.
"""
import os
import time

_REQUIRED = ('PARCEL_TOOLS_OWNER_EMAIL', 'PARCEL_TOOLS_PUBLIC_HOST', 'PARCEL_TOOLS_DATA')
_MAX_FAILURES = 5
_WINDOW_SECONDS = 15 * 60
_failures = {}


def enabled() -> bool:
    return os.environ.get('PARCEL_TOOLS_WEB') == '1'


def data_root() -> str:
    return os.path.abspath(os.environ['PARCEL_TOOLS_DATA'])


def workspace() -> str:
    """The only folder the owner's files live in."""
    return os.path.join(data_root(), 'Documents')


def public_host() -> str:
    return os.environ.get('PARCEL_TOOLS_PUBLIC_HOST', '').strip().lower()


def is_owner(email: str) -> bool:
    owner = os.environ.get('PARCEL_TOOLS_OWNER_EMAIL', '').strip().lower()
    return bool(owner) and email.strip().lower() == owner


def confine(path: str) -> str:
    """The real location of a path, which must be inside the workspace. Relative paths start there."""
    root = os.path.realpath(workspace())
    if '\x00' in path or '\\' in path:
        raise PermissionError(path)
    full = os.path.realpath(os.path.join(root, path))
    if full != root and not full.startswith(root + os.sep):
        raise PermissionError(path)
    return full


def allowed(path: str) -> bool:
    """For paths found inside files: always fine on the desktop, workspace only on the web."""
    if not enabled():
        return True
    try:
        confine(path)
        return True
    except PermissionError:
        return False


def find_in_workspace(name: str):
    """Newest file with this name anywhere in the workspace, or None."""
    matches = [os.path.join(folder, name)
               for folder, _, files in os.walk(os.path.realpath(workspace()))
               if name in files and not os.path.islink(os.path.join(folder, name))]
    return max(matches, key=os.path.getmtime) if matches else None


def configure() -> None:
    """Call once at start-up, before any data path is worked out."""
    if not enabled():
        return
    missing = [name for name in _REQUIRED if not os.environ.get(name, '').strip()]
    if missing:
        raise RuntimeError('Web mode needs these settings: ' + ', '.join(missing))
    root = data_root()
    # The backend already stores its data under, and searches for moved files in, the home folder.
    # Pointing home at the persistent disk keeps both inside it.
    os.environ['HOME'] = root
    os.environ['LOCALAPPDATA'] = root
    os.environ['PORTABLE_EXECUTABLE_DIR'] = '1'
    os.makedirs(workspace(), exist_ok=True)


def login_blocked(visitor: str) -> bool:
    recent = [t for t in _failures.get(visitor, []) if time.time() - t < _WINDOW_SECONDS]
    _failures[visitor] = recent
    return len(recent) >= _MAX_FAILURES


def record_login_failure(visitor: str) -> None:
    _failures.setdefault(visitor, []).append(time.time())


def reset_login_limit() -> None:
    _failures.clear()
