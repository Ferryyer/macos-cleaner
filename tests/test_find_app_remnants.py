"""No live application inventory or home directory is needed for these tests."""

import importlib.util
import io
import os
import plistlib
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts' / 'find_app_remnants.py'
SPEC = importlib.util.spec_from_file_location('find_app_remnants', SCRIPT)
APPS = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(APPS)
MIB = 1024 * 1024


class AppInventoryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve() / 'home'
        self.system = self.home.parent / 'Applications'
        self.system.mkdir()
        self.library = self.home / 'Library'
        self.data = self.library / 'Containers'
        self.home.mkdir()
        for mock in (patch.object(Path, 'home', return_value=self.home),
                     patch.object(APPS, 'SYSTEM_APPS', self.system)):
            mock.start()
            self.addCleanup(mock.stop)

    def bundle(self, name='Example.app', root=None):
        info = (root or self.system) / name / 'Contents' / 'Info.plist'
        info.parent.mkdir(parents=True)
        return info

    def review(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with patch.object(sys, 'argv', ['script', *args]), \
             redirect_stdout(out), redirect_stderr(err):
            status = APPS.main()
        report = out.getvalue()
        self.assertNotIn('Recommended Deletions', report)
        self.assertNotIn('No orphaned data', report)
        self.assertNotIn('Confidence', report)
        return status, report, err.getvalue()

    def test_exclude_known_bundle_helpers_names_and_system_data_before_du(self):
        self.bundle().write_bytes(plistlib.dumps({'CFBundleIdentifier': 'org.sample.writer'}))
        self.bundle('Personal Tool.APP', self.home / 'Applications').write_bytes(
            plistlib.dumps({'CFBundleIdentifier': 'org.sample.editor'}, fmt=plistlib.FMT_BINARY))
        for name in ('org.sample.writer', 'ORG.sample.WRITER.helper', 'Example Data',
                     'PersonalTool', 'org.sample.editor.savedState', 'com.apple.settings'):
            (self.data / name).mkdir(parents=True)
        with patch.object(APPS, 'get_dir_size') as measure:
            status, out, err = self.review()
            measure.assert_not_called()
        self.assertEqual((status, err), (0, ''))
        self.assertIn('2 names and 2 bundle identifiers', out)

    def test_unreadable_identifier_never_recommends_deletion(self):
        info = self.bundle()
        (self.data / 'org.sample.writer').mkdir(parents=True)
        for content in (b'broken', plistlib.dumps([]), plistlib.dumps({}),
                        plistlib.dumps({'CFBundleIdentifier': '  '})):
            with self.subTest(content=content[:10]):
                info.write_bytes(content)
                status, out, err = self.review('--min-size', '0')
                self.assertEqual(status, 1)
                self.assertIn('unknown bundle identifier', err)
                self.assertIn('Ownership remains unknown', out)
                self.assertIn('org.sample.writer', out)

    def test_unmatched_data_is_a_review_item_with_escaped_name(self):
        for name in ('first', 'second\nname', 'below'):
            (self.data / name).mkdir(parents=True)
        with patch.object(APPS, 'get_dir_size', side_effect=lambda p:
                          (9 if Path(p).name == 'below' else 10) * MIB):
            status, out, err = self.review()
        self.assertEqual((status, err), (0, ''))
        self.assertIn('manual review', out)
        self.assertIn('Physical space release is unknown', out)
        self.assertLess(out.index("'first'"), out.index(r"'second\nname'"))
        self.assertNotIn('below', out)
        self.assertIn('20.0 MB', out)

    def test_failed_measurements_stay_unknown_and_keep_valid_siblings(self):
        for name in ('large', 'unknown'):
            (self.data / name).mkdir(parents=True)
        with patch.object(APPS, 'get_dir_size', side_effect=lambda p:
                          16 * MIB if Path(p).name == 'large' else None):
            status, out, err = self.review()
        self.assertEqual(status, 1)
        self.assertIn('INCOMPLETE SCAN', err)
        self.assertIn('unknown size', err)
        self.assertIn('16.0 MB', out)
        self.assertIn('shown: 1', out)

    def test_nonzero_or_missing_du_is_never_measured_zero(self):
        (self.data / 'test').mkdir(parents=True)
        for result in [subprocess.CompletedProcess([], 1, b'123\tpartial'),
                       subprocess.CompletedProcess([], 0, b'invalid'),
                       subprocess.TimeoutExpired(['du'], 30), FileNotFoundError()]:
            with self.subTest(result=result), patch.object(APPS.subprocess, 'run', side_effect=[result]):
                status, out, err = self.review('--min-size', '0')
                self.assertEqual(status, 1)
                self.assertIn('unknown size', err)
                self.assertIn('displayed entries: unknown', out)
                self.assertNotIn('0.0 B', out)

    def test_access_failures_are_different_from_missing_optional_directories(self):
        self.assertEqual(self.review()[0], 0)
        self.data.mkdir(parents=True)
        real_scan = os.scandir

        def deny(path):
            if path in (self.system, self.data):
                raise PermissionError
            return real_scan(path)

        with patch.object(APPS.os, 'scandir', side_effect=deny):
            status, out, err = self.review()
        self.assertEqual(status, 1)
        self.assertIn('inventory incomplete', out)
        self.assertEqual(err.count('cannot finish reading'), 2)

    def test_do_not_open_linked_bundles_or_identifiers(self):
        other = self.home / 'elsewhere'
        original = self.bundle('Other.app', other)
        original.write_bytes(plistlib.dumps({'CFBundleIdentifier': 'org.sample.linked'}))
        (self.system / 'Alias.app').symlink_to(original.parents[1])
        self.bundle().symlink_to(original)
        with patch.object(APPS.plistlib, 'load') as read:
            status, _, err = self.review()
            read.assert_not_called()
        self.assertEqual(status, 1)
        self.assertEqual(err.count('unknown bundle identifier'), 2)

    def test_do_not_measure_linked_entries_or_traverse_linked_roots(self):
        self.data.mkdir(parents=True)
        (self.data / 'alias').symlink_to(self.system)
        (self.library / 'Preferences').symlink_to(self.system)
        with patch.object(APPS, 'get_dir_size') as measure:
            status, _, err = self.review()
            measure.assert_not_called()
        self.assertEqual(status, 1)
        self.assertIn('linked root', err)

    def test_linked_library_stops_before_scanning_its_children(self):
        self.library.symlink_to(self.system)
        with patch.object(APPS, 'analyze_library_dir') as analyze:
            status, _, err = self.review()
            analyze.assert_not_called()
        self.assertEqual(status, 1)
        self.assertIn('Library', err)

    def test_negative_threshold_rejected_before_any_inventory(self):
        with patch.object(APPS, 'get_installed_apps') as scan, self.assertRaises(SystemExit) as raised:
            self.review('--min-size', '-1')
        self.assertEqual(raised.exception.code, 2)
        scan.assert_not_called()


if __name__ == '__main__':
    unittest.main()
