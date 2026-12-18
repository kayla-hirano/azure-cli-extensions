# --------------------------------------------------------------------------------------------
# Copyright (c) Microsoft Corporation. All rights reserved.
# Licensed under the MIT License. See License.txt in the project root for license information.
# --------------------------------------------------------------------------------------------

"""Test read-only status inspection over isolated instance records."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from knack.util import CLIError

from azext_enclave import _instance, _status
from ._helpers import LinuxFilesystemTest


class StatusTest(LinuxFilesystemTest):
    """Keep status filesystem observations local and deterministic."""

    def setUp(self):
        super().setUp()
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / 'instances'
        self.image = Path(temporary.name) / 'image.igvm'
        self.root.mkdir(mode=0o700)
        self.name = 'demo-01234567-89ab-4cde-8fab-0123456789ab'
        self.directory = self.root / self.name
        self.directory.mkdir(mode=0o700)
        patches = (
            patch.object(_status.sys, 'platform', 'linux'),
            patch.object(_status.os, 'geteuid', return_value=0, create=True),
            patch.object(_instance, '_private_root', return_value=self.root),
            patch.object(_instance, 'check_private'),
            patch('azext_enclave._cleanup._regular_file', side_effect=lambda path: path.lstat()),
            patch.object(_instance, 'observe_process', side_effect=self.observe_process),
        )
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.host_slot_patcher = patch.object(_status, '_observe_host_slot', return_value=('not-held', None))
        self.host_slot_patcher.start()
        self.addCleanup(self.host_slot_patcher.stop)

    @staticmethod
    def observe_process(record):
        if record is None:
            return {'state': 'not-recorded', 'pid': None, 'reason': None}
        return {'state': 'exited', 'pid': record['pid'], 'reason': None}

    @staticmethod
    def identity(pid, start='1', command='a'):
        return {
            'pid': pid, 'boot': '00000000-0000-0000-0000-000000000001',
            'start': start, 'command': command * 64,
        }

    def write_state(self, **updates):
        state = {
            'schema': 1, 'name': self.name, 'status': 'starting',
            'expected_logs': [], 'igvm': str(self.image), 'igvm_sha256': 'a' * 64,
        }
        state.update(updates)
        _instance.write_record(self.directory / 'instance.json', state)
        return state

    def test_starting_instance_and_lock_files_list_as_incomplete(self):
        self.write_state()
        (self.root / (self.name + '.lock')).write_text('')
        result = _status.status()
        self.assertFalse(result['complete'])
        self.assertEqual([entry['name'] for entry in result['instances']], [self.name])
        entry = result['instances'][0]
        self.assertEqual(entry['processes']['supervisor']['state'], 'not-recorded')
        self.assertEqual(entry['issues'][0]['code'], 'partial-ownership')
        self.assertNotIn('expected_measurement', entry)
        detail = _status.status(self.name)['instances'][0]
        self.assertEqual(detail['expected_measurement']['measurements'], {})
        self.assertIsNone(detail['expected_measurement']['source'])

    def test_named_mode_is_exact_and_rejects_paths(self):
        self.write_state()
        self.assertEqual(_status.status(self.name)['instances'][0]['name'], self.name)
        for unsafe in ('../' + self.name, self.name + '/child', self.name + r'\child', '..'):
            with self.subTest(name=unsafe), self.assertRaisesRegex(CLIError, 'exact retained-instance name'):
                _status.status(unsafe)

    def test_partial_runtime_ownership_is_incomplete_not_a_record_error(self):
        supervisor = self.identity(20)
        self.write_state(status='running')
        _instance.write_record(self.directory / 'runtime.json', {
            'supervisor': supervisor,
            'openvmm': self.identity(21, start='2', command='b'),
        })
        result = _status.status(self.name)
        self.assertFalse(result['complete'])
        self.assertEqual(result['instances'][0]['processes']['supervisor']['state'], 'exited')
        self.assertEqual(result['instances'][0]['issues'][0]['code'], 'partial-ownership')

    def test_conflicting_published_supervisor_identities_are_rejected(self):
        self.write_state(supervisor=self.identity(20))
        _instance.write_record(self.directory / 'runtime.json', {
            'supervisor': self.identity(21),
            'openvmm': self.identity(22, start='2', command='b'),
        })
        with self.assertRaisesRegex(CLIError, 'disagrees between instance and runtime'):
            _status.status(self.name)

    def test_missing_state_root_returns_empty_inventory_and_host_observation(self):
        self.directory.rmdir()
        self.root.rmdir()
        result = _status.status()
        self.assertEqual(result['instances'], [])
        self.assertEqual(result['host']['slot'], 'not-held')
        self.assertTrue(result['complete'])

    def test_unsafe_host_state_root_is_reported_as_unavailable(self):
        self.write_state()
        self.host_slot_patcher.stop()
        original_private_root = _instance._private_root

        def private_root(path, create=True):
            if path == _instance.HOST_STATE_DIR:
                raise CLIError('State directory must not contain symlinks')
            return original_private_root(path, create)

        with patch.object(_instance, '_private_root', side_effect=private_root):
            result = _status.status()
        self.assertEqual(result['host']['slot'], 'unavailable')
        self.assertFalse(result['complete'])

    def test_missing_named_instance_fails(self):
        self.directory.rmdir()
        with self.assertRaisesRegex(CLIError, 'instance not found'):
            _status.status(self.name)

    def test_table_output_has_one_row_per_instance_and_host_only_row(self):
        self.write_state()
        result = _status.status()
        rows = _status.status_table(result)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['Name'], self.name)
        self.assertEqual(rows[0]['Host slot'], 'not-held')
        self.directory.joinpath('instance.json').unlink()
        self.directory.rmdir()
        empty = {'host': {'slot': 'held'}, 'instances': []}
        self.assertEqual(_status.status_table(empty)[0]['Name'], '(no instances)')

    def test_process_identity_validation_rejects_malformed_records(self):
        self.write_state(supervisor={'pid': True})
        with self.assertRaisesRegex(CLIError, 'Invalid Enclave process identity'):
            _status.status(self.name)

    def test_measurement_is_read_from_matching_create_record_in_named_mode(self):
        self.write_state()
        record = self.image.with_name('image.measurements.json')
        for image_sha256, expected_snp, reason in (
                ('a' * 64, 'ab' * 48, None),
                ('0' * 64, None, 'measurement record does not match the launched image'),
                (None, None, _status.NO_MEASUREMENT_RECORD)):
            with self.subTest(image_sha256=image_sha256):
                if image_sha256 is None:
                    record.unlink()
                else:
                    record.write_text(json.dumps({
                        'schema_version': 1, 'igvm_sha256': image_sha256,
                        'measurements': {'snp': 'ab' * 48},
                    }), encoding='utf-8')
                value = _status.status(self.name)['instances'][0]['expected_measurement']
                self.assertEqual(value['measurements'], {'snp': expected_snp} if expected_snp else {})
                self.assertEqual(value['source'], 'create-record' if expected_snp else None)
                self.assertEqual(value['unavailable_reason'], reason)

    def test_list_mode_does_not_read_measurement_records(self):
        self.write_state()
        with patch.object(_status, '_expected_measurement') as read:
            entry = _status.status()['instances'][0]
        read.assert_not_called()
        self.assertNotIn('expected_measurement', entry)


if __name__ == '__main__':
    unittest.main()
