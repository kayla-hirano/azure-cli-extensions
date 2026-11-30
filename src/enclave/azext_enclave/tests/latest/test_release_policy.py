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
            Path('image.igvm'), {'snp': 'AB' * 48}))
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
        self.assertEqual(result, {'igvm': 'image.igvm', 'measurements': {'snp': 'AB' * 48}})
        self.assertEqual(json.loads(self.default.read_text()), release_policy('AB' * 48))

    def test_chosen_path(self) -> None:
        self.create(release_policy_file='policy.json')
        self.assertEqual(json.loads(Path('policy.json').read_text()), release_policy('AB' * 48))
        self.assertFalse(self.default.exists())

    def test_debug_image_has_no_policy(self) -> None:
        self.cmd.cli_ctx.data['safe_params'] = ['--debug']
        self.create()
        self.build.assert_called_once()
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
        Path('adir').mkdir()
        for kwargs, debug, message in (
                ({}, False, 'already exists'),
                ({'release_policy_file': 'missing/policy.json'}, False, 'directory does not exist'),
                ({'release_policy_file': 'image.igvm', 'force': True}, False, 'must not overwrite the output image'),
                ({'release_policy_file': 'new.json'}, True, 'non-debug'),
                ({'release_policy_file': 'adir', 'force': True}, False, 'not a regular file')):
            self.cmd.cli_ctx.data['safe_params'] = ['--debug'] if debug else []
            with self.subTest(kwargs=kwargs), self.assertRaisesRegex(CLIError, message):
                self.create(**kwargs)
        self.build.assert_not_called()
        self.assertEqual(self.default.read_text(), 'keep')

    def test_never_overwrites_inputs_or_image(self) -> None:
        for name in ('my-app', 'init.sh', 'key.pem', 'image.igvm'):
            Path(name).write_text(name)
        Path('bundle').mkdir()
        Path('bundle', 'kernel').write_text('kernel')
        inputs = {'init_script': 'init.sh', 'signing_key': 'key.pem', 'force': True, 'yes': True}
        for path, message in (('my-app', 'application'), ('init.sh', 'init script'), ('key.pem', 'signing key'),
                              ('bundle/kernel', 'dependency bundle'), ('bundle/new.json', 'dependency bundle'),
                              ('IMAGE.IGVM', 'output image')):
            with self.subTest(path=path), self.assertRaisesRegex(CLIError, 'must not overwrite the ' + message):
                self.create(release_policy_file=path, **inputs)
        self.build.assert_not_called()
        for name in ('my-app', 'init.sh', 'key.pem', 'image.igvm'):
            self.assertEqual(Path(name).read_text(), name)
        self.assertEqual(Path('bundle', 'kernel').read_text(), 'kernel')

    def test_never_overwrites_packaged_dependencies(self) -> None:
        self.assertIn(custom.DEPENDENCIES_DIR, builder.DEFAULT_INIT_SCRIPT.parents)
        # A stand-in package directory, so a failure cannot overwrite the real default init script.
        packaged = Path('packaged').resolve()
        (packaged / 'initramfs').mkdir(parents=True)
        init = packaged / 'initramfs' / 'enclave-init'
        init.write_text('init')
        with patch.object(custom, 'DEPENDENCIES_DIR', packaged):
            for path in (init, packaged / 'new.json'):
                with self.subTest(path=path), \
                        self.assertRaisesRegex(CLIError, 'must not overwrite the packaged dependencies'):
                    self.create(release_policy_file=str(path), force=True, yes=True)
        self.build.assert_not_called()
        self.assertEqual(init.read_text(), 'init')

    def test_cleanup_failure_after_publish_says_no_policy(self) -> None:
        def publish_then_fail_cleanup(**_kwargs):
            Path('image.igvm').write_text('image')
            raise builder.IgvmBuildError('Cleanup failed', stage='cleanup')
        self.build.side_effect = publish_then_fail_cleanup
        with self.assertRaisesRegex(CLIError, 'image was created, but no release policy was written'):
            self.create()
        self.assertFalse(self.default.exists())

    def test_cleanup_failure_keeping_old_image_has_no_note(self) -> None:
        Path('image.igvm').write_text('old')
        self.build.side_effect = builder.IgvmBuildError('Cleanup failed', stage='cleanup')
        with patch.object(custom, 'user_confirmation'), self.assertRaises(CLIError) as raised:
            self.create(force=True, yes=True)
        self.assertNotIn('no release policy was written', str(raised.exception))


if __name__ == '__main__':
    unittest.main()
