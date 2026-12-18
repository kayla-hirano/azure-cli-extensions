# --------------------------------------------------------------------------------------------
# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License. See License.txt in the project root for license information.
# --------------------------------------------------------------------------------------------

"""Check the key release policy template that create writes for an image."""

import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from knack.util import CLIError

from azext_enclave import _image_builder as builder
from azext_enclave import custom
from azext_enclave._release_policy import release_policy


class ReleasePolicyTest(unittest.TestCase):
    """Check the policy template and when create writes it."""

    def setUp(self) -> None:
        self.cmd = SimpleNamespace(cli_ctx=SimpleNamespace(data={'safe_params': []}))
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(directory.name)
        self.default = Path('image.policy.json')
        build = patch.object(builder, 'build_igvm', return_value=builder.IgvmBuildResult(
            Path('image.igvm'), {'snp': 'AB' * 48}, 'a' * 64))
        self.build = build.start()
        self.addCleanup(build.stop)

    def create(self, **kwargs) -> dict:
        return custom.create_enclave(self.cmd, 'image.igvm', application='my-app',
                                     dependency_bundle='bundle', **kwargs)

    def test_policy_rules(self) -> None:
        self.assertEqual(release_policy('AB' * 48), {'version': '1.0.0', 'anyOf': [{
            'authority': '<MAA_URL>',
            'allOf': [
                {'claim': 'x-ms-attestation-type', 'equals': 'sevsnpvm'},
                {'claim': 'x-ms-sevsnpvm-is-debuggable', 'equals': False},
                {'claim': 'x-ms-sevsnpvm-migration-allowed', 'equals': False},
                {'claim': 'x-ms-sevsnpvm-vmpl', 'equals': 0},
                {'claim': 'x-ms-sevsnpvm-launchmeasurement', 'equals': 'ab' * 48},
            ]}]})

    def test_default_policy_next_to_image(self) -> None:
        result = self.create()
        self.assertEqual(result, {'igvm': 'image.igvm', 'measurements': {'snp': 'AB' * 48},
                                  'measurementsFile': str(Path('image.measurements.json').resolve()),
                                  'releasePolicy': str(self.default.resolve())})
        self.assertEqual(json.loads(self.default.read_text()), release_policy('AB' * 48))
        record = json.loads(Path('image.measurements.json').read_text())
        self.assertEqual(record, {
            'schema_version': 1,
            'igvm_sha256': 'a' * 64,
            'measurements': {'snp': 'ab' * 48},
        })

    def test_chosen_path(self) -> None:
        result = self.create(release_policy_file='policy.json')
        self.assertEqual(result['releasePolicy'], str(Path('policy.json').resolve()))
        self.assertEqual(result['measurementsFile'], str(Path('image.measurements.json').resolve()))
        self.assertEqual(json.loads(Path('policy.json').read_text()), release_policy('AB' * 48))
        self.assertFalse(self.default.exists())

    def test_debug_image_has_no_policy(self) -> None:
        self.cmd.cli_ctx.data['safe_params'] = ['--debug']
        result = self.create()
        self.build.assert_called_once()
        self.assertNotIn('releasePolicy', result)
        self.assertEqual(result['measurementsFile'], str(Path('image.measurements.json').resolve()))
        self.assertFalse(self.default.exists())

    def test_force_replaces_policy_after_confirmation(self) -> None:
        self.default.write_text('old')
        with patch.object(custom, 'user_confirmation') as confirm:
            self.create(force=True, yes=True)
        confirm.assert_called_once()
        self.assertTrue(confirm.call_args.args[1])
        self.assertEqual(json.loads(self.default.read_text()), release_policy('AB' * 48))

    def test_declined_replacement_changes_nothing(self) -> None:
        self.default.write_text('old')
        with patch.object(custom, 'user_confirmation', side_effect=CLIError('Operation cancelled.')), \
                self.assertRaisesRegex(CLIError, 'cancelled'):
            self.create(force=True)
        self.build.assert_not_called()
        self.assertEqual(self.default.read_text(), 'old')

    def test_rejected_before_build(self) -> None:
        self.default.write_text('keep')
        for kwargs, debug, message in (
                ({}, False, 'already exists'),
                ({'release_policy_file': 'missing/policy.json'}, False, 'directory does not exist'),
                ({'release_policy_file': 'image.igvm', 'force': True}, False, 'must not overwrite the output image'),
                ({'release_policy_file': 'new.json'}, True, 'non-debug')):
            self.cmd.cli_ctx.data['safe_params'] = ['--debug'] if debug else []
            with self.subTest(kwargs=kwargs), self.assertRaisesRegex(CLIError, message):
                self.create(**kwargs)
        self.build.assert_not_called()
        self.assertEqual(self.default.read_text(), 'keep')

    def test_measurement_record_conflicts_and_existing_file_are_rejected_before_build(self) -> None:
        Path('image.measurements.json').write_text('keep')
        with self.assertRaisesRegex(CLIError, 'Measurement record must not overwrite the release policy'):
            self.create(release_policy_file='image.measurements.json', force=True, yes=True)
        with self.assertRaisesRegex(CLIError, 'Output sidecar already exists.*--force'):
            self.create()
        self.build.assert_not_called()
        self.assertEqual(Path('image.measurements.json').read_text(), 'keep')

    def test_never_overwrites_inputs_or_image(self) -> None:
        for name in ('my-app', 'init.sh', 'key.pem', 'bundle', 'image.igvm'):
            Path(name).write_text(name)
        inputs = {'init_script': 'init.sh', 'signing_key': 'key.pem', 'force': True, 'yes': True}
        for path, message in (('my-app', 'application'), ('init.sh', 'init script'), ('key.pem', 'signing key'),
                              ('bundle', 'dependency bundle'), ('./image.igvm', 'output image')):
            with self.subTest(path=path), self.assertRaisesRegex(CLIError, 'must not overwrite the ' + message):
                self.create(release_policy_file=path, **inputs)
        self.build.assert_not_called()
        for name in ('my-app', 'init.sh', 'key.pem', 'bundle', 'image.igvm'):
            self.assertEqual(Path(name).read_text(), name)

    def test_never_overwrites_packaged_defaults(self) -> None:
        # Stand-ins for the packaged files, so a failure cannot overwrite the real ones.
        Path('packaged-bundle.tar.gz').write_text('bundle')
        Path('packaged-init').write_text('init')
        with patch.object(custom, 'DEFAULT_DEPENDENCY_BUNDLE', Path('packaged-bundle.tar.gz').resolve()), \
                patch.object(builder, 'DEFAULT_INIT_SCRIPT', Path('packaged-init').resolve()):
            for path, message in (('packaged-bundle.tar.gz', 'dependency bundle'), ('packaged-init', 'init script')):
                with self.subTest(path=path), self.assertRaisesRegex(CLIError, 'must not overwrite the ' + message):
                    custom.create_enclave(self.cmd, 'image.igvm', application='my-app', release_policy_file=path,
                                          force=True, yes=True)
        self.build.assert_not_called()
        self.assertEqual(Path('packaged-bundle.tar.gz').read_text(), 'bundle')
        self.assertEqual(Path('packaged-init').read_text(), 'init')

    def test_never_overwrites_file_inside_dependency_bundle_directory(self) -> None:
        Path('bundle').mkdir()
        Path('bundle', 'manifest.json').write_text('manifest')
        with self.assertRaisesRegex(CLIError, 'must not overwrite the dependency bundle'):
            custom.create_enclave(self.cmd, 'image.igvm', application='my-app', dependency_bundle='bundle',
                                  release_policy_file='bundle/manifest.json', force=True, yes=True)
        self.build.assert_not_called()
        self.assertEqual(Path('bundle', 'manifest.json').read_text(), 'manifest')


if __name__ == '__main__':
    unittest.main()
