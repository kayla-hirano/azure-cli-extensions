# --------------------------------------------------------------------------------------------
# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License. See License.txt in the project root for license information.
# --------------------------------------------------------------------------------------------

"""Expose Enclave command handlers while keeping build and lifecycle logic out of CLI registration."""

import json
import os
import tempfile
from pathlib import Path
from typing import Optional

from azure.cli.core.commands import AzCliCommand
from azure.cli.core.util import user_confirmation
from knack.log import get_logger
from knack.util import CLIError


logger = get_logger(__name__)
DEPENDENCIES_DIR = Path(__file__).parent / 'dependencies'
DEFAULT_DEPENDENCY_BUNDLE = DEPENDENCIES_DIR / 'dependencies.tar.gz'


def setup_enclave(yes: bool = False) -> dict:
    """Prepare supported host dependencies without modifying the developer environment."""
    from ._setup import setup_host
    try:
        return setup_host(yes)
    except (OSError, ValueError) as error:
        raise CLIError('Unable to set up Enclave host: {}'.format(error)) from error


def create_enclave(cmd: AzCliCommand, output_file: str, application: str, workspace: Optional[str] = None,
                   dependency_bundle: Optional[str] = None, init_script: Optional[str] = None,
                   signing_key: Optional[str] = None,
                   keep_intermediates: bool = False, app_cmd_line: Optional[str] = None,
                   force: bool = False, yes: bool = False, release_policy_file: Optional[str] = None) -> dict:
    """Compose an IGVM from trusted dependencies and a caller-supplied application."""
    from ._image_builder import (DEFAULT_INIT_SCRIPT, IgvmBuildError, SnpBuildOptions, build_igvm,
                                 validate_build_configuration)
    from ._isolation import IsolationType, load_isolation
    try:
        configuration = load_isolation()
        enable_guest_debug = '--debug' in cmd.cli_ctx.data['safe_params']
        isolation_options: Optional[SnpBuildOptions] = None
        if signing_key is not None:
            if configuration.isolation_type != IsolationType.SNP:
                raise ValueError(
                    'SNP ID-block signing is not supported for isolation type: ' + configuration.isolation_type)
            isolation_options = SnpBuildOptions(signing_key=Path(signing_key).expanduser())
        isolation_options = validate_build_configuration(
            configuration, isolation_options=isolation_options, enable_guest_debug=enable_guest_debug)
        output = Path(output_file).expanduser()
        policy_file = None
        if release_policy_file is not None:
            if enable_guest_debug:
                raise ValueError('--release-policy-file requires a non-debug image; the policy denies debug enclaves')
            policy_file = Path(release_policy_file).expanduser()
            if not policy_file.parent.is_dir():
                raise ValueError('Release policy directory does not exist: {}'.format(policy_file.parent))
        elif not enable_guest_debug:
            # Next to the image; the build creates the output directory if needed.
            policy_file = output.with_name(output.stem + '.policy.json')
        measurement_file = output.with_name(output.stem + '.measurements.json')
        protected_paths = (
            ('output image', output_file),
            ('application', application),
            ('init script', init_script if init_script is not None else DEFAULT_INIT_SCRIPT),
            ('signing key', signing_key),
            ('dependency bundle', dependency_bundle if dependency_bundle is not None
             else DEFAULT_DEPENDENCY_BUNDLE),
        )
        for label, path in protected_paths:
            if path is not None and measurement_file.resolve() == Path(path).expanduser().resolve():
                raise ValueError('Measurement record must not overwrite the {}: {}'.format(label, measurement_file))
        if policy_file is not None:
            # Even --force --yes must not replace the image or a build input, including the packaged defaults.
            policy_path = policy_file.resolve()
            for label, path in protected_paths:
                if path is not None and policy_path == Path(path).expanduser().resolve():
                    raise ValueError('Release policy file must not overwrite the {}: {}'.format(label, policy_file))
            if dependency_bundle is not None:
                bundle_path = Path(dependency_bundle).expanduser().resolve()
                if bundle_path.is_dir() and bundle_path in policy_path.parents:
                    raise ValueError('Release policy file must not overwrite the dependency bundle: {}'.format(
                        policy_file))
        if policy_file is not None and policy_file.resolve() == measurement_file.resolve():
            raise ValueError('Measurement record must not overwrite the release policy file: {}'.format(
                measurement_file))
        if dependency_bundle is not None:
            bundle_path = Path(dependency_bundle).expanduser().resolve()
            if bundle_path.is_dir() and bundle_path in measurement_file.resolve().parents:
                raise ValueError('Measurement record must not be written inside the dependency bundle: {}'.format(
                    measurement_file))
        existing_sidecars = [str(path) for path in (policy_file, measurement_file)
                             if path is not None and os.path.lexists(path)]
        if existing_sidecars:
            if not force:
                raise ValueError('Output sidecar already exists: {}. Use --force to replace it'.format(
                    ', '.join(existing_sidecars)))
            user_confirmation('Replace existing output sidecar(s) after a successful build: {}?'.format(
                ', '.join(existing_sidecars)), yes)
    except (OSError, ValueError) as error:
        raise CLIError('Unable to create Enclave image: {}'.format(error)) from error
    bundle = Path(dependency_bundle).expanduser() if dependency_bundle is not None else DEFAULT_DEPENDENCY_BUNDLE
    if dependency_bundle is None and not bundle.is_file():
        raise CLIError(
            'The packaged dependency bundle is missing at {}. Reinstall the extension, '
            'or supply --dependency-bundle with a trusted archive '
            'or bundle directory.'.format(bundle))
    if enable_guest_debug:
        logger.warning(
            'Debug mode is enabled. Secure Key Release (SKR) policies that require a non-debug enclave '
            'will deny key release. For testing, ensure your SKR policy explicitly allows debug-enabled '
            'enclaves; do not use debug mode in production.')
    try:
        result = build_igvm(
            dependency_bundle=bundle,
            application=Path(application).expanduser(),
            init_script=Path(init_script).expanduser() if init_script is not None else None,
            app_cmd_line=app_cmd_line,
            workspace=Path(workspace).expanduser() if workspace is not None else None,
            output=Path(output_file).expanduser(),
            keep_intermediates=keep_intermediates,
            force=force,
            yes=yes,
            enable_guest_debug=enable_guest_debug,
            isolation_options=isolation_options,
            logger=logger,
            configuration=configuration)
    except IgvmBuildError as error:
        detail = 'Unable to create Enclave image: {}'.format(error)
        if error.workspace is not None:
            detail += '\nBuild workspace available at: {}'.format(error.workspace)
        raise CLIError(detail) from error
    response = {'igvm': str(result.igvm), 'measurements': result.measurements}
    response['measurementsFile'] = _write_measurement_record(measurement_file, result, force)
    if policy_file is not None:
        response['releasePolicy'] = _write_release_policy(policy_file, result, force)
    return response


def _write_measurement_record(measurement_file: Path, result, force: bool) -> str:
    """Atomically save create's expected measurement bound to the published image hash."""
    record = {
        'schema_version': 1,
        'igvm_sha256': result.igvm_sha256,
        'measurements': {
            name: value.lower() if name == 'snp' else value
            for name, value in result.measurements.items()
        },
    }
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
                mode='w', encoding='utf-8', prefix='.' + measurement_file.name + '-',
                suffix='.tmp', dir=str(measurement_file.parent), delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(record, stream, sort_keys=True)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        temporary.chmod(0o644)
        if force:
            os.replace(str(temporary), str(measurement_file))
        else:
            os.link(str(temporary), str(measurement_file))
            temporary.unlink()
        if os.name == 'posix':
            descriptor = os.open(str(measurement_file.parent), os.O_RDONLY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
    except OSError as error:
        raise CLIError(
            'Created {} (SNP measurement {}), but unable to write measurement record {}: {}'.format(
                result.igvm, result.measurements.get('snp', 'unavailable'), measurement_file, error)) from error
    finally:
        if temporary is not None:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass
    return str(measurement_file.resolve())


def _write_release_policy(policy_file: Path, result, force: bool) -> str:
    """Write the image's release policy template and return its absolute path."""
    from ._release_policy import release_policy
    try:
        with policy_file.open('w' if force else 'x', encoding='utf-8') as stream:
            json.dump(release_policy(result.measurements['snp']), stream, indent=2)
            stream.write('\n')
    except OSError as error:
        raise CLIError('Created {} (SNP measurement {}), but unable to write the release policy: {}'.format(
            result.igvm, result.measurements['snp'], error)) from error
    return str(policy_file.resolve())


def _instance_result(state: dict) -> dict:
    """Keep process ownership records internal while exposing the supervisor PID."""
    excluded = {'directory', 'expected_logs', 'openvmm', 'openvmm_sha256', 'supervisor'}
    result = {key: value for key, value in state.items() if key not in excluded}
    if state.get('supervisor') is not None:
        result['supervisor_pid'] = state['supervisor']['pid']
    return result


def launch_enclave(igvm: str, name_prefix: str = 'enclave', openvmm: str = 'openvmm',
                   timeout: float = 120,
                   allow_untested_runtime: bool = False, force: bool = False, yes: bool = False) -> dict:
    """Delegate local RPC launch and translate filesystem/record errors for Azure CLI users."""
    from ._lifecycle import launch
    try:
        return _instance_result(launch(igvm, name_prefix, openvmm, timeout, allow_untested_runtime, force, yes))
    except (OSError, ValueError, KeyError) as error:
        raise CLIError('Unable to launch Enclave instance: {}'.format(error)) from error


def destroy_enclave(name: str, timeout: float = 30, discard_logs: bool = False) -> dict:
    """Delegate instance teardown and translate filesystem/record errors for Azure CLI users."""
    from ._lifecycle import destroy
    try:
        return destroy(name, timeout, discard_logs)
    except (OSError, ValueError, KeyError) as error:
        raise CLIError('Unable to destroy Enclave instance: {}'.format(error)) from error


def status_enclave(name: Optional[str] = None) -> dict:
    """Return read-only retained instance and host-slot observations."""
    from ._status import status
    try:
        return status(name)
    except CLIError:
        raise
    except (OSError, ValueError, KeyError) as error:
        raise CLIError('Unable to inspect Enclave status: {}'.format(error)) from error
