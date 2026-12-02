# --------------------------------------------------------------------------------------------
# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License. See License.txt in the project root for license information.
# --------------------------------------------------------------------------------------------

"""Coordinate local L1 launch/destroy, RPC calls, guest readiness, and failure recovery."""

import hashlib
from io import BufferedReader, BufferedRWPair
import json
import os
import re
import secrets
import socket
import stat
import subprocess
import sys
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Callable, Optional, Tuple, Union

import grpc
from azure.cli.core.util import user_confirmation
from knack.log import get_logger
from knack.util import CLIError

from . import _instance
from ._instance import (HostBusyError, alive, check_private, cleanup_sockets, host_lock, identity,
                        instance_lock, instance_path, new_name, read_record, require_host, stop_owned,
                        sync_directory, write_record)
from ._cleanup import (LOG_NAMES, archive_path, finalize, finalization_error, read_private_record,
                       staging_path)
from ._isolation import IsolationType, load_isolation
from ._rpc import VmClient, create_request, validate_launch_configuration
from ._runtime import resolve_runtime
from .rpc import vmservice_pb2 as vm

logger = get_logger(__name__)
MAX_LINE_BYTES = 4 * 1024 * 1024
GUEST_VSOCK_PORT = 4050


def _instance_info(directory: Path) -> dict:
    """Describe instance endpoints and retained evidence for both lifecycle commands."""
    return {
        'directory': str(directory),
        'vsock': {'port': GUEST_VSOCK_PORT, 'socket': str(directory / 'vsock.sock')},
        'rpc_socket': str(directory / 'rpc.sock'),
        'logs': {
            'openvmm': str(directory / 'openvmm.log'),
            'supervisor': str(directory / 'supervisor.log'),
            'com1': str(directory / 'com1.log'),
        },
        'instance_file': str(directory / 'instance.json'),
        'response_file': str(directory / 'response.json'),
    }


def read_line(stream: Union[BufferedReader, BufferedRWPair], connection: Optional[socket.socket] = None,
              deadline: Optional[float] = None) -> bytes:
    """Read a buffered relay line in chunks without consuming bytes from the next line."""
    line = bytearray()
    while len(line) <= MAX_LINE_BYTES:
        if connection is not None and deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CLIError('Guest response timed out.')
            connection.settimeout(min(5, remaining))
        available = stream.peek(1)
        if not available:
            break
        newline = available.find(b'\n')
        size = len(available) if newline < 0 else newline + 1
        chunk = stream.read(min(size, MAX_LINE_BYTES + 1 - len(line)))
        line.extend(chunk)
        if chunk.endswith(b'\n'):
            break
    if not line:
        # The relay can close before the guest listener is ready; let the readiness loop retry.
        raise ConnectionError('Guest relay closed before returning a response.')
    if not line.endswith(b'\n') or len(line) > MAX_LINE_BYTES:
        raise CLIError('Guest relay returned an oversized or unterminated response.')
    return bytes(line)


def _validate_snp_response(value: object) -> None:
    """Check SNP evidence type, length, and hexadecimal encoding without verifying attestation."""
    evidence = value.get('evidence', {}) if isinstance(value, dict) else {}
    report = (evidence.get('report')
              if isinstance(evidence, dict) and evidence.get('tee') == IsolationType.SNP else None)
    if not isinstance(report, str) or len(report) != 2368:
        raise CLIError('Guest did not return a 1184-byte SNP report; mock evidence is rejected.')
    try:
        bytes.fromhex(report)
    except ValueError as error:
        raise CLIError('Guest SNP report is not valid hexadecimal.') from error


def _guest_response_validator(isolation_type: IsolationType) -> Callable[[object], None]:
    """Select an implemented evidence-shape validator before opening the guest connection."""
    if isolation_type == IsolationType.SNP:
        return _validate_snp_response
    raise CLIError('Guest readiness is not implemented for isolation type: ' + isolation_type)


def probe_guest(directory: Path, deadline: float, isolation_type: IsolationType = IsolationType.SNP) -> None:
    """Retry the shared guest exchange and retain evidence after type-specific shape checks."""
    validate_response = _guest_response_validator(isolation_type)
    last_error = 'Guest relay has not become available.'
    challenge = secrets.token_hex(32)
    while time.monotonic() < deadline:
        runtime = read_record(directory / 'runtime.json')
        if not alive(runtime['openvmm']) or not alive(runtime['supervisor']):
            raise CLIError('OpenVMM or its supervisor exited; inspect the instance logs.')
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                connection.settimeout(min(5, max(0.01, deadline - time.monotonic())))
                connection.connect(str(directory / 'vsock.sock'))
                with connection.makefile('rwb') as stream:
                    stream.write('CONNECT {}\n'.format(GUEST_VSOCK_PORT).encode('ascii'))
                    stream.flush()
                    if not read_line(stream, connection, deadline).startswith(b'OK '):
                        raise CLIError('OpenVMM rejected the guest relay connection.')
                    stream.write(json.dumps({
                        'challenge': challenge, 'payload': 'hello world',
                    }).encode('utf-8') + b'\n')
                    stream.flush()
                    response = read_line(stream, connection, deadline)
            value = json.loads(response)
            validate_response(value)
        except OSError as error:
            last_error = str(error)
            logger.debug('Waiting for enclave application: %s', error)
            time.sleep(min(0.5, max(0, deadline - time.monotonic())))
        except (ValueError, TypeError) as error:
            raise CLIError('Invalid guest JSON response: {}'.format(error)) from error
        else:
            descriptor = os.open(str(directory / 'response.json'),
                                 os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(descriptor, 'wb') as output:
                output.write(response)
                output.flush()
                os.fsync(output.fileno())
            sync_directory(directory)
            return
    raise CLIError('Guest readiness timed out: {}'.format(last_error))


def _wait_runtime(directory: Path, supervisor: dict, deadline: float) -> dict:
    """Wait for the supervisor to publish matching, live OpenVMM process ownership."""
    while time.monotonic() < deadline:
        if not alive(supervisor):
            raise CLIError('OpenVMM supervisor exited; inspect supervisor.log and openvmm.log.')
        if (directory / 'runtime.json').exists():
            runtime = read_record(directory / 'runtime.json')
            if runtime['supervisor'] != supervisor:
                raise CLIError('Runtime supervisor identity does not match the launched supervisor; '
                               'retain instance state for investigation.')
            if not alive(runtime['openvmm']):
                raise CLIError('OpenVMM exited before startup completed; inspect openvmm.log and supervisor.log.')
            return runtime
        time.sleep(0.1)
    raise CLIError('Timed out starting the OpenVMM supervisor.')


def _stop_runtime(directory: Path, state: dict) -> None:
    """Finish owned-process cleanup after RPC shutdown or launch rollback, retaining evidence."""
    # Recovery only: prefer TeardownVM/Quit; the worker terminates and reaps its own OpenVMM child.
    if state.get('supervisor'):
        deadline = time.monotonic() + 2
        while alive(state['supervisor']) and time.monotonic() < deadline:
            time.sleep(0.1)
        if alive(state['supervisor']):
            logger.warning('Stopping the owned supervisor with signals after its exit grace period.')
        stop_owned(state['supervisor'], timeout=15)
    if (directory / 'runtime.json').exists():
        runtime = read_record(directory / 'runtime.json')
        if alive(runtime['openvmm']):
            logger.warning('Recovering the still-running owned OpenVMM process with signals.')
        stop_owned(runtime['openvmm'])
    cleanup_sockets(directory)


def _file_digest(path: Path) -> str:
    """Hash an input in bounded chunks so instance records identify the selected artifacts."""
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def _start_supervisor(directory: Path, state: dict, host_lock_fd: int) -> None:
    """Create expected logs, then start the persistent OpenVMM owner and save its identity."""
    environment = os.environ.copy()
    environment['PYTHONPATH'] = str(Path(__file__).resolve().parent.parent) + (
        os.pathsep + environment['PYTHONPATH'] if environment.get('PYTHONPATH') else '')
    for name in LOG_NAMES:
        descriptor = os.open(str(directory / name), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        os.close(descriptor)
    state['expected_logs'] = list(LOG_NAMES)
    write_record(directory / 'instance.json', state)
    with (directory / 'supervisor.log').open('ab') as log:
        worker = subprocess.Popen(
            [sys.executable, '-m', 'azext_enclave._worker', str(directory), str(host_lock_fd)],
            stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
            env=environment, start_new_session=True, close_fds=True, pass_fds=(host_lock_fd,))
    state['supervisor'] = identity(worker.pid)
    if state['supervisor'] is None:
        worker.wait(timeout=5)
        raise CLIError('Supervisor failed to start; inspect supervisor.log.')
    write_record(directory / 'instance.json', state)


def _rollback_launch(directory: Path, state: dict, error: BaseException) -> None:
    """Attempt RPC rollback and owned-process recovery, retaining failure evidence."""
    state.update(status='failed', error=str(error))
    # A timed-out CreateVM may have succeeded, so request server exit before signal recovery.
    try:
        if (directory / 'rpc.sock').is_socket():
            with VmClient(directory / 'rpc.sock', time.monotonic() + 5) as client:
                client.call('Quit')
    except (CLIError, OSError) as cleanup_error:
        logger.warning('RPC rollback failed; attempting owned-process recovery: %s', cleanup_error)
    try:
        _stop_runtime(directory, state)
    except (CLIError, OSError) as cleanup_error:
        state['cleanup_error'] = str(cleanup_error)
        logger.error('Launch cleanup incomplete: %s', cleanup_error)
    write_record(directory / 'instance.json', state)


def launch(igvm: str, name_prefix: str = 'enclave', openvmm: str = 'openvmm',
           timeout: float = 120,
           allow_untested_runtime: bool = False, force: bool = False, yes: bool = False) -> dict:
    """Create and resume an instance through shared supervision, persistence, and recovery."""
    name = new_name(name_prefix)
    configuration = load_isolation()
    validate_launch_configuration(configuration)
    _guest_response_validator(configuration.isolation_type)
    require_host(timeout)
    image = Path(igvm).expanduser().resolve()
    if not image.is_file():
        raise CLIError('IGVM file not found: {}'.format(image))
    for required in configuration.character_devices:
        device = Path(required)
        if not device.exists() or not stat.S_ISCHR(device.stat().st_mode):
            raise CLIError('L1 requires the {} character device.'.format(required))
    executable = resolve_runtime(openvmm, allow_untested_runtime)
    executable_digest = _file_digest(executable)
    image_digest = _file_digest(image)
    directory = instance_path(name)
    deadline = time.monotonic() + timeout
    with _launch_host_lock(force, yes) as host_lock_fd, instance_lock(directory):
        if force:
            # Consent and the old instance's bounded destroy do not consume the new launch's readiness timeout.
            deadline = time.monotonic() + timeout
        if directory.exists() or directory.is_symlink():
            raise CLIError('Generated instance name already exists; retry launch. Existing state is retained.')
        archive = archive_path(name)
        if archive.exists() or archive.is_symlink():
            raise CLIError('Generated name already has an archive; retry launch. Archive retained: {}'.format(archive))
        staging = staging_path(archive)
        if staging.exists() or staging.is_symlink():
            raise CLIError('Generated name has unfinished log staging; retry launch. Staging retained: {}'.format(
                staging))
        directory.mkdir(mode=0o700)
        sync_directory(directory.parent)
        state = {
            'schema': 1, 'name': name, 'status': 'starting', 'igvm': str(image),
            'openvmm': str(executable), 'directory': str(directory),
            'openvmm_sha256': executable_digest, 'igvm_sha256': image_digest,
            'attestation_verified': False,
            'expected_logs': [],
        }
        state.update(_instance_info(directory))
        write_record(directory / 'instance.json', state)
        try:
            _start_supervisor(directory, state, host_lock_fd)
            # Process ownership must be published before waiting for the gRPC endpoint to be usable.
            _wait_runtime(directory, state['supervisor'], deadline)
            with VmClient(directory / 'rpc.sock', deadline) as client:
                client.ready()
                # CreateVM allocates a paused guest; ResumeVM starts guest execution.
                client.call('CreateVM', create_request(image, directory, name, configuration))
                state['status'] = 'paused'
                write_record(directory / 'instance.json', state)
                client.call('ResumeVM')
            # Closing the client channel leaves OpenVMM running. Probe the guest via vsock, not gRPC.
            probe_guest(directory, deadline, configuration.isolation_type)
            state['status'] = 'running'
            write_record(directory / 'instance.json', state)
            logger.warning(
                '%s report received; its signature, measurement and trust chain are NOT verified.',
                configuration.isolation_type)
            return state
        except (CLIError, OSError, ValueError, KeyError, subprocess.SubprocessError, KeyboardInterrupt) as error:
            try:
                _rollback_launch(directory, state, error)
            except (CLIError, OSError, ValueError, KeyError, subprocess.SubprocessError) as cleanup_error:
                logger.error('Failed to finish launch rollback for %s; retain %s for recovery: %s',
                             name, directory, cleanup_error)
            raise CLIError('Launch failed for {name}: {error}. State and logs retained in {directory}. '
                           'Retry cleanup with az enclave destroy --name {name}.'.format(
                               name=name, error=error, directory=directory)) from error


def _validate_process(record: object) -> None:
    """Validate saved process information before destroy uses it for shutdown and cleanup."""
    if (not isinstance(record, dict) or not isinstance(record.get('pid'), int)
            or isinstance(record['pid'], bool) or record['pid'] <= 1
            or set(record) != {'pid', 'boot', 'start', 'command'}
            or any(not isinstance(record.get(key), str) or not record[key]
                   for key in ('boot', 'start', 'command'))
            or not re.fullmatch(r'[0-9]+', record['start'])
            or not re.fullmatch(r'[0-9a-f]{64}', record['command'])
            or not re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', record['boot'])):
        raise CLIError('Invalid process identity; shutdown cannot be confirmed. Retain state for manual recovery.')


def _validate_ownership(supervisor: Optional[dict], runtime: dict) -> None:
    """Check that instance and runtime records identify the same supervisor before destroy uses the runtime."""
    if supervisor is not None:
        _validate_process(supervisor)
    if runtime:
        _validate_process(runtime.get('openvmm'))
        _validate_process(runtime.get('supervisor'))
        if runtime['supervisor'] != supervisor:
            raise CLIError('Runtime ownership is inconsistent; refusing to use its endpoint.')


def _holds_host_lock(process: dict) -> bool:
    """Check whether the recorded process is still alive and holds the host-wide Enclave lock."""
    if not alive(process):
        return False
    lock = _instance._private_root(_instance.HOST_STATE_DIR, create=False) / 'enclave.lock'
    info = lock.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise CLIError('Unsafe Enclave host lock; refusing forced launch.')
    proc = Path('/proc') / str(process['pid'])
    try:
        for entry in (proc / 'fdinfo').iterdir():
            # Match the locked inode, not merely an open descriptor or a live recorded process.
            if any(line.split()[2:5] == ['FLOCK', 'ADVISORY', 'WRITE']
                   for line in entry.read_text().splitlines() if line.startswith('lock:')):
                descriptor = (proc / 'fd' / entry.name).stat()
                if (descriptor.st_dev, descriptor.st_ino) == (info.st_dev, info.st_ino):
                    return alive(process)
    except (FileNotFoundError, ProcessLookupError):
        return False
    return False


def _blocking_instance() -> str:
    """Find the managed instance holding the host-wide lock so --force can destroy it.

    Raise an error unless exactly one instance can be safely identified.
    """
    root = _instance._private_root(_instance.DEFAULT_STATE_DIR, create=False)
    candidates = []
    for directory in root.iterdir() if root.exists() else ():
        if directory.is_symlink():
            raise CLIError('Symlink instance state; refusing forced launch: {}'.format(directory))
        if not directory.is_dir():
            continue
        with instance_lock(directory):
            # Discovery must not change records or log policy before the user confirms destruction.
            check_private(directory)
            state = read_private_record(directory / 'instance.json')
            if state.get('schema') != 1 or state.get('name') != directory.name or 'cleanup_phase' in state:
                raise CLIError('Cannot identify a safe live Enclave instance for --force: {}'.format(directory))
            runtime_path = directory / 'runtime.json'
            runtime = (read_private_record(runtime_path)
                       if runtime_path.exists() or runtime_path.is_symlink() else {})
            if runtime_path.exists() and not runtime:
                raise CLIError('Empty runtime ownership record; refusing forced launch.')
            supervisor = state.get('supervisor')
            _validate_ownership(runtime.get('supervisor') if supervisor is None else supervisor, runtime)
            processes = [state.get('supervisor'), runtime.get('supervisor'), runtime.get('openvmm')]
            if any(process and _holds_host_lock(process) for process in processes):
                candidates.append(directory.name)
    if len(candidates) != 1:
        raise CLIError('Occupied host slot cannot be uniquely identified as an owned live Enclave instance. '
                       'No instances were destroyed; inspect host state before retrying.')
    return candidates[0]


@contextmanager
def _launch_host_lock(force: bool, yes: bool):
    """Acquire the host-wide lock before launch.

    If busy and --force is set, ask for approval, destroy the blocking instance
    while preserving its logs, and retry once. Otherwise, report the lock error.
    """
    with ExitStack() as stack:
        try:
            descriptor = stack.enter_context(host_lock())
        except HostBusyError:
            if not force:
                raise
            name = _blocking_instance()
            user_confirmation('Destroy the live Enclave instance {} occupying this L1 and archive its logs? '
                              'Its IGVM image will be preserved.'.format(name), yes)
            # Destroy needs the host lock after shutdown; never call it while holding that lock.
            destroy(name, retain_logs=True)
            # A competing launch wins safely; never destroy another runtime on this retry.
            descriptor = stack.enter_context(host_lock())
        yield descriptor


def _shutdown_runtime(directory: Path, process: dict, deadline: float) -> None:
    """Tear down the guest and quit its owned server, accepting a lost reply only after exit."""
    with VmClient(directory / 'rpc.sock', deadline) as client:
        properties = client.call('PropertiesVM')
        if properties.state != vm.Uninitialized:
            # TeardownVM releases the guest's resources but does not stop the RPC server.
            client.call('TeardownVM')
        try:
            client.call('Quit')
        except CLIError as error:
            cause = error.__cause__
            if not isinstance(cause, grpc.RpcError) or cause.code() != grpc.StatusCode.UNAVAILABLE:
                raise
            # OpenVMM can exit before acknowledging Quit; verify exit without sending signals.
            while alive(process):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise
                time.sleep(min(0.1, remaining))
            logger.debug('OpenVMM exited before acknowledging Quit: %s', error)


def _prepare_destroy(directory: Path, name: str, discard_logs: bool) -> Tuple[dict, dict]:
    """Load validated ownership and persist the log policy before attempting shutdown."""
    check_private(directory)
    try:
        state = read_private_record(directory / 'instance.json')
    except (CLIError, OSError, ValueError) as error:
        raise finalization_error(directory, {}, error) from error
    if state.get('schema') != 1 or state.get('name') != name:
        raise CLIError('Unsupported or mismatched Enclave instance record: {}. '
                       'Manual cleanup is required; inspect this record before removing any files.'.format(
                           directory / 'instance.json'))
    if 'cleanup_phase' in state:
        raise finalization_error(directory, state, CLIError('An earlier cleanup attempt did not complete.'))
    # Match full process identities, not just PIDs, before trusting the management endpoint.
    runtime_path = directory / 'runtime.json'
    runtime = {}
    if runtime_path.exists() or runtime_path.is_symlink():
        runtime = read_private_record(runtime_path)
        if not runtime:
            raise CLIError('Empty runtime ownership record; shutdown cannot be confirmed: {}'.format(runtime_path))
    recover_supervisor = bool(runtime) and state.get('supervisor') is None
    supervisor = runtime.get('supervisor') if recover_supervisor else state.get('supervisor')
    _validate_ownership(supervisor, runtime)
    if recover_supervisor:
        logger.warning('Recovering the missing supervisor identity from the owned runtime record: %s', runtime_path)
        state['supervisor'] = supervisor
        write_record(directory / 'instance.json', state)
    policy = 'discard' if discard_logs else state.get('log_policy', 'retain')
    if policy not in ('retain', 'discard'):
        raise CLIError('Invalid persisted log policy; retain state for manual recovery: {}'.format(directory))
    state['log_policy'] = policy
    write_record(directory / 'instance.json', state)
    return state, runtime


def _record_destroy_failure(directory: Path, state: dict) -> None:
    """Report persistence errors without masking the shutdown or cleanup failure."""
    try:
        write_record(directory / 'instance.json', state)
    except OSError as error:
        logger.error('Unable to save destroy failure in %s: %s. Retain the instance directory for recovery.',
                     directory / 'instance.json', error)


def _shutdown_instance(directory: Path, state: dict, runtime: dict, timeout: float) -> None:
    """Stop through RPC before owned-process recovery, retaining state on either failure."""
    server_alive = bool(runtime.get('openvmm')) and alive(runtime['openvmm'])
    worker_alive = bool(state.get('supervisor')) and alive(state['supervisor'])
    if server_alive:
        if not worker_alive:
            logger.warning('The supervisor has exited; attempting to shut down the remaining owned OpenVMM '
                           'process via RPC.')
        try:
            if not (directory / 'rpc.sock').is_socket():
                raise CLIError('Owned OpenVMM is alive but RPC socket is missing; destruction is unconfirmed.')
            _shutdown_runtime(directory, runtime['openvmm'], time.monotonic() + timeout)
        except (CLIError, OSError, KeyboardInterrupt) as error:
            # Preserve a retryable failure rather than forcing shutdown after unconfirmed RPC.
            state['status'] = 'destroy-failed'
            state['error'] = str(error) or 'Shutdown interrupted.'
            _record_destroy_failure(directory, state)
            raise CLIError('Destroy RPC failed; instance retained for retry: {}. Name: {}. State/logs: {}.'.format(
                state['error'], state['name'], directory)) from error
    # Also reconcile a crashed server/supervisor rather than treating a missing socket as success.
    try:
        _stop_runtime(directory, state)
    except (CLIError, OSError, KeyboardInterrupt) as error:
        state.update(status='destroy-failed', cleanup_error=str(error) or 'Cleanup interrupted.')
        _record_destroy_failure(directory, state)
        raise CLIError('Destroy cleanup incomplete; instance retained for retry: {}. Name: {}. State/logs: {}.'.format(
            state['cleanup_error'], state['name'], directory)) from error
    if (directory / 'worker-error.json').exists():
        logger.warning('The supervisor is stopped but encountered an error while running; '
                       'inspect supervisor.log for details. Continuing cleanup.')
    state['status'] = 'cleanup-pending'
    state.pop('error', None)
    state.pop('cleanup_error', None)
    write_record(directory / 'instance.json', state)


def destroy(name: str, timeout: float = 30, discard_logs: bool = False,
            *, retain_logs: bool = False) -> dict:
    """Confirm shutdown, retain logs unless explicitly discarded, and release instance state."""
    require_host(timeout)
    root = _instance._private_root(_instance.DEFAULT_STATE_DIR, create=False)
    directory = next((entry for entry in root.iterdir() if entry.name == name), None) if root.exists() else None
    if directory is None:
        raise CLIError('Enclave instance not found: {}'.format(name))
    if directory.is_symlink():
        raise CLIError('Instance directory must not be a symlink.')
    with instance_lock(directory):
        if not directory.exists():
            raise CLIError('Enclave instance not found: {}'.format(name))
        state, runtime = _prepare_destroy(directory, name, discard_logs)
        if retain_logs:
            # Replacement preserves diagnostics even if an earlier destroy requested discarding logs.
            state['log_policy'] = 'retain'
            write_record(directory / 'instance.json', state)
        _shutdown_instance(directory, state, runtime, timeout)
        try:
            with host_lock():
                return finalize(directory, state)
        except (CLIError, OSError, KeyboardInterrupt) as error:
            reason = error
            if isinstance(error, HostBusyError):
                reason = CLIError(
                    'Cannot finalize destroy because the host-wide Enclave lock is still held by a runtime '
                    'or another lifecycle operation. Confirm the lock owner has exited before retrying cleanup; '
                    'instance state and logs are retained.')
            raise finalization_error(directory, state, reason) from error
