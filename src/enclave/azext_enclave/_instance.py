# --------------------------------------------------------------------------------------------
# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License. See License.txt in the project root for license information.
# --------------------------------------------------------------------------------------------

"""Manage private instance records, exclusive command locks, and Linux process ownership."""

import hashlib
import json
import math
import os
import re
import signal
import stat
import sys
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Dict, Iterator, Optional

from knack.util import CLIError

DEFAULT_STATE_DIR = '/var/lib/enclave/instances'
HOST_STATE_DIR = '/run/enclave'
NAME_PREFIX_PATTERN = r'[a-zA-Z0-9][a-zA-Z0-9_-]{0,23}'


class HostBusyError(CLIError):
    """Distinguish an occupied runtime slot from unsafe or inaccessible host state."""


def new_name(prefix: str) -> str:
    """Validate a launch prefix before generating its immutable lifecycle name."""
    if not isinstance(prefix, str) or not re.fullmatch(NAME_PREFIX_PATTERN, prefix):
        raise CLIError('--name-prefix must be 1-24 ASCII letters, digits, underscores or hyphens, '
                       'starting with a letter or digit.')
    return '{}-{}'.format(prefix, uuid.uuid4())


def require_host(timeout: float) -> None:
    """Require the local Linux/root execution environment and a valid timeout."""
    if sys.platform != 'linux':
        raise CLIError('Enclave launch/destroy must run locally on Linux L1.')
    if os.geteuid() != 0:
        raise CLIError('Run Enclave launch/destroy as root on L1.')
    if not math.isfinite(timeout) or timeout <= 0:
        raise CLIError('--timeout must be a finite positive number of seconds.')


def instance_path(name: str) -> Path:
    """Construct a generated launch name's path under the private state root."""
    base = _private_root(DEFAULT_STATE_DIR)
    directory = base / name
    if directory.is_symlink():
        raise CLIError('Instance directory must not be a symlink.')
    return directory


def _private_root(root: str, create: bool = True) -> Path:
    """Validate a private directory path and optionally create it, flushing new directory entries to storage."""
    base = Path(root).absolute()
    # Never resolve through a symlink into another instance or an untrusted state directory.
    for path in list(reversed(base.parents)) + [base]:
        if path.is_symlink():
            raise CLIError('State directory must not contain symlinks: {}'.format(path))
    if create:
        missing = [path for path in [base] + list(base.parents) if not path.exists()]
        for path in reversed(missing):
            path.mkdir(mode=0o700, exist_ok=True)
        for path in missing:
            sync_directory(path.parent)
    if base.exists():
        check_private(base)
    return base


def sync_directory(path: Path) -> None:
    """Flush file creation, rename and deletion changes in a directory to storage."""
    descriptor = os.open(str(path), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def check_private(path: Path) -> None:
    """Reject directories with the wrong owner, type, or group/other permissions."""
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise CLIError('Enclave state directory must be owned by the caller with mode 0700: {}'.format(path))


@contextmanager
def instance_lock(directory: Path, busy_error: str = 'Another command is managing this Enclave instance.',
                  busy_type=CLIError
                  ) -> Iterator[int]:
    """Hold a nonblocking flock, exposing its descriptor for explicit child inheritance."""
    import fcntl
    lock_path = directory.parent / (directory.name + '.lock')
    descriptor = os.open(str(lock_path), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(descriptor)
        if info.st_uid != os.geteuid() or not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
            raise CLIError('Unsafe Enclave instance lock: {}'.format(lock_path))
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            # Force launch handles host contention only, never permission or unsafe-state failures.
            raise busy_type(busy_error) from error
        yield descriptor
    finally:
        os.close(descriptor)


@contextmanager
def host_lock() -> Iterator[int]:
    """Reserve the single Enclave runtime slot independently of instance names."""
    directory = _private_root(HOST_STATE_DIR) / 'enclave'
    with instance_lock(
            directory, 'An enclave is already starting or running on this L1. '
            'Destroy the existing instance before launching another.', busy_type=HostBusyError) as descriptor:
        # Only close our descriptor on exit: inherited copies keep the flock held until all owners exit.
        yield descriptor


def write_record(path: Path, value: dict) -> None:
    """Write a private JSON record via a flushed temporary file and atomic replacement."""
    temporary = path.with_suffix('.tmp')
    descriptor = os.open(str(temporary), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, 'w', encoding='utf-8') as stream:
        json.dump(value, stream, sort_keys=True)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(str(temporary), str(path))
    sync_directory(path.parent)


def read_record(path: Path) -> dict:
    """Load a JSON record and reject non-object contents before callers inspect its fields."""
    with path.open(encoding='utf-8') as stream:
        value = json.load(stream)
    if not isinstance(value, dict):
        raise CLIError('Invalid Enclave record: {}'.format(path))
    return value


def identity(pid: int) -> Optional[Dict[str, object]]:
    """Capture boot/start/command identity from /proc, returning None for exited or zombie processes."""
    try:
        proc = Path('/proc') / str(pid)
        fields = (proc / 'stat').read_text().rsplit(')', 1)[1].split()
        if fields[0] == 'Z':
            return None
        return {
            'pid': pid,
            'start': fields[19],
            'boot': Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
            'command': hashlib.sha256((proc / 'cmdline').read_bytes()).hexdigest(),
        }
    except (FileNotFoundError, ProcessLookupError):
        return None


def alive(record: dict) -> bool:
    """Check that the recorded PID still belongs to the same live process."""
    pid = record.get('pid')
    return isinstance(pid, int) and pid > 1 and identity(pid) == record


def observe_process(record: Optional[dict]) -> dict:
    """Describe a saved process identity without signaling it."""
    if record is None:
        return {'state': 'not-recorded', 'pid': None, 'reason': None}
    try:
        current = identity(record['pid'])
    except (OSError, IndexError, ValueError) as error:
        return {'state': 'unavailable', 'pid': record['pid'], 'reason': str(error)}
    if current is None:
        return {'state': 'exited', 'pid': record['pid'], 'reason': None}
    if current != record:
        return {'state': 'identity-mismatch', 'pid': record['pid'],
                'reason': 'PID no longer matches the recorded process identity'}
    return {'state': 'alive', 'pid': record['pid'], 'reason': None}


def stop_owned(record: dict, timeout: float = 10) -> None:
    """Apply bounded TERM/KILL recovery only while the recorded process identity matches."""
    # PID plus boot/start/command identity prevents cleanup from signaling a reused PID.
    if not alive(record):
        return
    try:
        os.kill(record['pid'], signal.SIGTERM)
    except ProcessLookupError:
        return
    deadline = time.monotonic() + timeout
    while alive(record) and time.monotonic() < deadline:
        time.sleep(0.1)
    if alive(record):
        try:
            os.kill(record['pid'], signal.SIGKILL)
        except ProcessLookupError:
            return
        deadline = time.monotonic() + 5
        while alive(record) and time.monotonic() < deadline:
            time.sleep(0.1)
    if alive(record):
        raise CLIError('Owned process did not exit: {}'.format(record['pid']))


def cleanup_sockets(directory: Path) -> None:
    """Remove known runtime sockets without deleting logs or unexpected filesystem entries."""
    for name in ('rpc.sock', 'serial.sock', 'vsock.sock'):
        path = directory / name
        if path.is_symlink():
            raise CLIError('Refusing to remove a symlink runtime path: {}'.format(path))
        if path.is_socket():
            path.unlink()
        elif path.exists():
            raise CLIError('Refusing to remove a non-socket runtime path: {}'.format(path))
