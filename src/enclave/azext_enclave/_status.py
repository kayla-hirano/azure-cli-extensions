# --------------------------------------------------------------------------------------------
# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License. See License.txt in the project root for license information.
# --------------------------------------------------------------------------------------------

"""Read retained Enclave state without acquiring locks or modifying host state."""

import json
import os
import re
import stat
import sys
import time
from pathlib import Path
from typing import Optional, Tuple

from knack.util import CLIError

from . import _instance
from ._cleanup import ARCHIVE_ROOT, read_private_record, staging_path

STATUSES = {
    'starting', 'paused', 'running', 'failed', 'destroy-failed',
    'cleanup-pending', 'cleanup-failed',
}
MAX_ATTEMPTS = 3
MEASUREMENT_RECORD_LIMIT = 65536
NO_MEASUREMENT_RECORD = 'no measurement record next to image (only images built by az enclave create have one)'


class _ChangingState(Exception):
    """Signal a transient record or directory replacement during inspection."""


def _inode(info: os.stat_result) -> Tuple[int, int]:
    """Return the device and inode pair that identifies a filesystem object."""
    return info.st_dev, info.st_ino


def _read_record(path: Path) -> Tuple[dict, Tuple[int, int]]:
    """Read a private JSON record and detect replacement while it was being read."""
    before = path.lstat()
    try:
        value = read_private_record(path)
    except FileNotFoundError:
        raise
    except (OSError, ValueError, CLIError) as error:
        raise CLIError('Unable to read Enclave record {}: {}'.format(path, error)) from error
    after = path.lstat()
    if _inode(before) != _inode(after):
        raise _ChangingState()
    return value, _inode(after)


def _optional_runtime(directory: Path) -> Tuple[Optional[dict], Optional[Tuple[int, int]]]:
    """Read runtime.json when the supervisor has published it, or return None before then."""
    path = directory / 'runtime.json'
    try:
        return _read_record(path)
    except FileNotFoundError:
        return None, None


def _validate_process(record: object, path: Path) -> dict:
    """Reject malformed saved process identities before they are used for observation."""
    if (not isinstance(record, dict) or not isinstance(record.get('pid'), int)
            or isinstance(record['pid'], bool) or record['pid'] <= 1
            or set(record) != {'pid', 'boot', 'start', 'command'}
            or any(not isinstance(record.get(key), str) or not record[key]
                   for key in ('boot', 'start', 'command'))
            or not re.fullmatch(r'[0-9]+', record['start'])
            or not re.fullmatch(r'[0-9a-f]{64}', record['command'])
            or not re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', record['boot'])):
        raise CLIError('Invalid Enclave process identity in {}.'.format(path))
    return record


def _recorded_processes(state: dict, runtime: Optional[dict], directory: Path) -> Tuple[dict, dict, list]:
    """Combine instance and runtime ownership records, reporting expected partial publication."""
    instance_supervisor = state.get('supervisor')
    if instance_supervisor is not None:
        _validate_process(instance_supervisor, directory / 'instance.json')

    runtime_supervisor = None
    openvmm = None
    if runtime is not None:
        if set(runtime) != {'supervisor', 'openvmm'}:
            raise CLIError('Invalid Enclave runtime ownership record: {}'.format(directory / 'runtime.json'))
        runtime_supervisor = _validate_process(runtime.get('supervisor'), directory / 'runtime.json')
        openvmm = _validate_process(runtime.get('openvmm'), directory / 'runtime.json')

    if instance_supervisor is not None and runtime_supervisor is not None \
            and instance_supervisor != runtime_supervisor:
        raise CLIError('Enclave supervisor identity disagrees between instance and runtime records: {}'.format(
            directory))

    supervisor = instance_supervisor or runtime_supervisor
    issues = []
    if runtime is not None and instance_supervisor is None:
        issues.append(_issue(directory, 'partial-ownership',
                             'Runtime ownership is published but instance.json has no supervisor identity.'))
    elif instance_supervisor is not None and runtime is None:
        issues.append(_issue(directory, 'partial-ownership',
                             'Supervisor is recorded but runtime.json is not yet available.'))
    elif supervisor is None:
        reason = ('Process ownership has not yet been published while launch is starting.'
                  if state.get('status') == 'starting'
                  else 'No process ownership is recorded; launch may have been interrupted.')
        issues.append(_issue(directory, 'partial-ownership', reason))
    return {'supervisor': supervisor, 'openvmm': openvmm}, {
        'supervisor': instance_supervisor, 'runtime_supervisor': runtime_supervisor,
    }, issues


def _issue(path: Path, code: str, reason: str) -> dict:
    """Build a structured observation issue for status output."""
    return {'scope': str(path), 'path': str(path), 'code': code, 'reason': reason}


def _host_lock_path() -> Path:
    """Return the host-wide lock file that reserves the single Enclave runtime slot."""
    return Path(_instance.HOST_STATE_DIR) / 'enclave.lock'


def _observe_host_slot() -> Tuple[str, Optional[str]]:
    """Report whether the host runtime slot is held, using /proc/locks without acquiring the lock."""
    try:
        _instance._private_root(_instance.HOST_STATE_DIR, create=False)
    except (OSError, CLIError) as error:
        return 'unavailable', str(error)
    lock_path = _host_lock_path()
    try:
        info = lock_path.lstat()
    except FileNotFoundError:
        return 'not-held', None
    except OSError as error:
        return 'unavailable', str(error)
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
            or info.st_mode & 0o077 or info.st_nlink != 1):
        return 'unavailable', 'Host lock file is not a private, owned regular file.'

    try:
        with Path('/proc/locks').open(encoding='ascii') as source:
            for line in source:
                fields = line.split()
                if len(fields) < 6 or fields[1] != 'FLOCK':
                    continue
                device = fields[5].split(':')
                if len(device) != 3:
                    continue
                try:
                    major, minor, inode = (int(value, 16) for value in device)
                except ValueError:
                    continue
                if (major == os.major(info.st_dev) and minor == os.minor(info.st_dev)
                        and inode == info.st_ino):
                    if _inode(lock_path.lstat()) != _inode(info):
                        return 'unavailable', 'Host lock file changed during inspection.'
                    return 'held', None
        if _inode(lock_path.lstat()) != _inode(info):
            return 'unavailable', 'Host lock file changed during inspection.'
        return 'not-held', None
    except (OSError, UnicodeError) as error:
        return 'unavailable', str(error)


def _path_state(path: Path) -> dict:
    """Report whether a diagnostic path exists without following or reading it."""
    try:
        path.lstat()
        exists = True
    except FileNotFoundError:
        exists = False
    except OSError:
        exists = None
    return {'path': str(path), 'exists': exists}


def _unavailable_measurement(reason: str) -> dict:
    """Build the expected-measurement result used when no trusted create record is available."""
    return {'measurements': {}, 'source': None, 'unavailable_reason': reason}


def _expected_measurement(igvm: object, igvm_sha256: object) -> dict:
    """Read create's measurement record only when it matches the image hash recorded by launch."""
    if (not isinstance(igvm, str) or not igvm or not isinstance(igvm_sha256, str)
            or not re.fullmatch(r'[0-9a-f]{64}', igvm_sha256)):
        return _unavailable_measurement('launch did not record the image path and hash')
    image = Path(igvm)
    record = image.with_name(image.stem + '.measurements.json')
    try:
        info = record.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > MEASUREMENT_RECORD_LIMIT:
            raise ValueError('measurement record is not a bounded regular file')
        descriptor = os.open(str(record), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, 'rb') as source:
            if _inode(os.fstat(source.fileno())) != _inode(info):
                raise ValueError('measurement record changed during inspection')
            raw = source.read(MEASUREMENT_RECORD_LIMIT + 1)
        if len(raw) > MEASUREMENT_RECORD_LIMIT:
            raise ValueError('measurement record exceeds 64 KiB')
        document = json.loads(raw.decode('utf-8'))
        if (not isinstance(document, dict)
                or isinstance(document.get('schema_version'), bool)
                or document.get('schema_version') != 1
                or not isinstance(document.get('igvm_sha256'), str)
                or not isinstance(document.get('measurements'), dict)
                or set(document['measurements']) != {'snp'}
                or not isinstance(document['measurements']['snp'], str)
                or not re.fullmatch(r'[0-9a-f]{96}', document['measurements']['snp'])):
            raise ValueError('measurement record has an invalid schema or measurement')
        if document['igvm_sha256'] != igvm_sha256:
            raise ValueError('measurement record does not match the launched image')
    except FileNotFoundError:
        return _unavailable_measurement(NO_MEASUREMENT_RECORD)
    except (OSError, UnicodeDecodeError, ValueError) as error:
        return _unavailable_measurement(str(error) or 'measurement record could not be read')
    return {'measurements': document['measurements'], 'source': 'create-record', 'unavailable_reason': None}


def _inspect_instance(directory: Path, original_directory_inode: Tuple[int, int]) -> Tuple[dict, bool]:
    """Inspect one instance from a consistent record snapshot, retrying if it changes."""
    for _ in range(MAX_ATTEMPTS):
        try:
            directory_before = directory.lstat()
            if _inode(directory_before) != original_directory_inode:
                raise _ChangingState()
            if not stat.S_ISDIR(directory_before.st_mode) or directory.is_symlink():
                raise CLIError('Enclave instance entry is not a directory: {}'.format(directory))
            _instance.check_private(directory)
            state_path = directory / 'instance.json'
            state, state_inode = _read_record(state_path)
            schema = state.get('schema')
            if (not isinstance(schema, int) or isinstance(schema, bool)
                    or schema != 1 or state.get('name') != directory.name):
                raise CLIError('Unsupported or mismatched Enclave instance record: {}'.format(state_path))
            if not isinstance(state.get('status'), str) or state['status'] not in STATUSES:
                raise CLIError('Unsupported Enclave lifecycle status in {}.'.format(state_path))
            runtime, runtime_inode = _optional_runtime(directory)
            processes, _ownership, issues = _recorded_processes(state, runtime, directory)
            process_observations = {
                name: _instance.observe_process(record) for name, record in processes.items()
            }

            current_state, current_state_inode = _read_record(state_path)
            if current_state_inode != state_inode or current_state != state:
                raise _ChangingState()
            runtime_path = directory / 'runtime.json'
            try:
                current_runtime_info = _inode(runtime_path.lstat())
            except FileNotFoundError:
                current_runtime_info = None
            if current_runtime_info != runtime_inode:
                raise _ChangingState()
            if _inode(directory.lstat()) != original_directory_inode:
                raise _ChangingState()

            if any(observation['state'] == 'unavailable' for observation in process_observations.values()):
                issues.append(_issue(directory, 'process-unavailable',
                                     'One or more process identities could not be observed.'))

            name = directory.name
            archive = Path(ARCHIVE_ROOT) / name
            logs = {log: _path_state(directory / (log + '.log'))
                    for log in ('com1', 'openvmm', 'supervisor')}
            sockets = {socket: _path_state(directory / (socket + '.sock'))
                       for socket in ('rpc', 'vsock', 'serial')}
            paths = {
                'instance_file': _path_state(state_path),
                'runtime_file': _path_state(runtime_path),
                'logs': logs,
                'sockets': sockets,
            }
            for group in paths.values():
                values = group.values() if isinstance(group, dict) and 'exists' not in group else (group,)
                for value in values:
                    if isinstance(value, dict) and value.get('exists') is None:
                        issues.append(_issue(Path(value['path']), 'path-unavailable',
                                             'Path availability could not be observed.'))
            entry = {
                'name': name,
                'recorded_status': state['status'],
                'instance_directory': str(directory),
                'processes': process_observations,
                'cleanup_phase': state.get('cleanup_phase'),
                'issues': issues,
                'igvm': {'path': state.get('igvm'), 'sha256': state.get('igvm_sha256')},
                'openvmm_executable': {'path': state.get('openvmm'), 'sha256': state.get('openvmm_sha256')},
                'expected_measurement': None,
                'attestation_verified': False,
                'error': state.get('error'),
                'cleanup_error': state.get('cleanup_error'),
                'log_policy': state.get('log_policy'),
                'log_disposition': state.get('log_disposition'),
                'archive_path': str(archive),
                'staging_path': str(staging_path(archive)),
                'recovery': ({'required': True, 'reason': 'Manual cleanup recovery is required.'}
                             if 'cleanup_phase' in state else None),
                'paths': paths,
            }
            complete = not issues and all(
                observation['state'] != 'unavailable' for observation in process_observations.values())
            return entry, complete
        except _ChangingState:
            time.sleep(0.01)
        except FileNotFoundError:
            time.sleep(0.01)
    raise _ChangingState()


def _unavailable_instance(directory: Path, reason: str) -> dict:
    """Represent a changing instance without inventing record or process state."""
    issue = _issue(directory, 'changing-state', reason)
    archive = Path(ARCHIVE_ROOT) / directory.name
    return {
        'name': directory.name,
        'recorded_status': None,
        'instance_directory': str(directory),
        'processes': {
            'supervisor': {'state': 'unavailable', 'pid': None, 'reason': reason},
            'openvmm': {'state': 'unavailable', 'pid': None, 'reason': reason},
        },
        'cleanup_phase': None,
        'issues': [issue],
        'igvm': {'path': None, 'sha256': None},
        'openvmm_executable': {'path': None, 'sha256': None},
        'expected_measurement': {
            'measurements': {}, 'source': None, 'unavailable_reason': 'instance record is unavailable',
        },
        'attestation_verified': False,
        'error': None,
        'cleanup_error': None,
        'log_policy': None,
        'log_disposition': None,
        'archive_path': str(archive),
        'staging_path': str(staging_path(archive)),
        'recovery': None,
        'paths': {
            'instance_file': _path_state(directory / 'instance.json'),
            'runtime_file': _path_state(directory / 'runtime.json'),
            'logs': {log: _path_state(directory / (log + '.log'))
                     for log in ('com1', 'openvmm', 'supervisor')},
            'sockets': {socket: _path_state(directory / (socket + '.sock'))
                        for socket in ('rpc', 'vsock', 'serial')},
        },
    }


def _validate_name(name: str) -> None:
    """Require --name to be one exact instance name rather than a path or prefix."""
    if (not isinstance(name, str) or not name or name in ('.', '..')
            or '/' in name or '\\' in name or '\x00' in name):
        raise CLIError('--name must be an exact retained-instance name, not a path or prefix.')


def status(name: Optional[str] = None) -> dict:
    """Return read-only observations for all retained instances or one exact name."""
    if sys.platform != 'linux':
        raise CLIError('Enclave status must run locally on Linux L1.')
    if not hasattr(os, 'geteuid') or os.geteuid() != 0:
        raise CLIError('Run Enclave status as root on L1.')
    if name is not None:
        _validate_name(name)

    root = _instance._private_root(_instance.DEFAULT_STATE_DIR, create=False)
    host_slot, host_reason = _observe_host_slot()
    issues = []
    complete = host_slot != 'unavailable'
    instances = []
    if root.exists():
        if name is not None:
            candidate = root / name
            try:
                info = candidate.lstat()
            except FileNotFoundError as error:
                raise CLIError('Enclave instance not found: {}'.format(name)) from error
            if not stat.S_ISDIR(info.st_mode) or candidate.is_symlink():
                raise CLIError('Enclave instance not found: {}'.format(name))
            candidates = [(candidate, _inode(info))]
        else:
            candidates = []
            for candidate in root.iterdir():
                if candidate.is_symlink():
                    raise CLIError('Symlink entry in Enclave instance state: {}'.format(candidate))
                info = candidate.lstat()
                if stat.S_ISREG(info.st_mode):
                    continue
                if not stat.S_ISDIR(info.st_mode):
                    raise CLIError('Unexpected entry in Enclave instance state: {}'.format(candidate))
                candidates.append((candidate, _inode(info)))

        for candidate, candidate_inode in sorted(candidates, key=lambda item: item[0].name):
            try:
                entry, observed_complete = _inspect_instance(candidate, candidate_inode)
            except _ChangingState:
                issue = _issue(candidate, 'changing-state', 'Instance changed or disappeared during inspection.')
                issues.append(issue)
                complete = False
                if name is None and not candidate.exists():
                    continue
                if name is not None and not candidate.exists():
                    raise CLIError('Enclave instance not found: {}'.format(name))
                entry = _unavailable_instance(candidate, issue['reason'])
                if name is None:
                    entry = {
                        key: entry[key] for key in (
                            'name', 'recorded_status', 'instance_directory', 'processes',
                            'cleanup_phase', 'issues',
                        )
                    }
                instances.append(entry)
                continue
            if name is not None:
                entry['expected_measurement'] = _expected_measurement(
                    entry['igvm']['path'], entry['igvm']['sha256'])
            instances.append(entry)
            issues.extend(entry['issues'])
            complete = complete and observed_complete
            if name is None:
                instances[-1] = {
                    key: entry[key] for key in (
                        'name', 'recorded_status', 'instance_directory', 'processes',
                        'cleanup_phase', 'issues',
                    )
                }
    elif name is not None:
        raise CLIError('Enclave instance not found: {}'.format(name))

    if host_slot == 'unavailable':
        issues.append(_issue(_host_lock_path(), 'host-slot-unavailable', host_reason or 'Host slot is unavailable.'))
    return {
        'schema_version': 1,
        'host': {'slot': host_slot, 'reason': host_reason},
        'instances': instances,
        'complete': complete,
        'issues': issues,
    }


def status_table(result: dict) -> list:
    """Format compact status summaries while preserving the full JSON contract."""
    host = result.get('host') or {}
    host_slot = host.get('slot', 'unavailable')
    instances = result.get('instances') or []
    if not instances:
        return [{
            'Name': '(no instances)', 'Recorded status': '', 'Supervisor': '',
            'OpenVMM': '', 'Host slot': host_slot,
        }]
    rows = []
    for instance in instances:
        processes = instance.get('processes') or {}
        supervisor = (processes.get('supervisor') or {}).get('state', 'unavailable')
        openvmm = (processes.get('openvmm') or {}).get('state', 'unavailable')
        rows.append({
            'Name': instance.get('name'),
            'Recorded status': instance.get('recorded_status'),
            'Supervisor': supervisor,
            'OpenVMM': openvmm,
            'Host slot': host_slot,
        })
    return rows
