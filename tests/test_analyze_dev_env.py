"""Exercise the Git inventory with a disposable home and no live developer tools."""

import importlib.util
import io
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import call, patch

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts' / 'analyze_dev_env.py'
SPEC = importlib.util.spec_from_file_location('analyze_dev_env', SCRIPT)
DEV = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(DEV)
MIB = 1024 * 1024


class GitInventoryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.root = self.home / 'code'
        self.repo = self.root / ' line\nbreak\t ' / '.git'
        self.repo.mkdir(parents=True)
        self.record = os.fsencode(self.repo) + b'\0'

    def run_inventory(self, cache=0):
        out, err = io.StringIO(), io.StringIO()
        with patch.object(Path, 'home', return_value=self.home), \
             patch.object(DEV, 'check_docker', return_value=0), \
             patch.object(DEV, 'check_homebrew', return_value=cache), \
             patch.object(DEV, 'check_npm', return_value=0), \
             patch.object(DEV, 'check_pip', return_value=0), \
             redirect_stdout(out), redirect_stderr(err):
            status = DEV.main()
        return status, out.getvalue(), err.getvalue()

    def test_real_find_and_du_keep_paths_intact_and_respect_depth(self):
        nested = self.root / 'group' / '项目' / '.git'
        nested.mkdir(parents=True)
        (self.root / 'too' / 'many' / 'levels' / '.git').mkdir(parents=True)
        (self.repo / '.git').mkdir()
        (self.root / 'alias').symlink_to(nested.parent)
        (self.repo / 'objects').write_bytes(b'abc')
        paths, issues = DEV.find_git_dirs(self.root)
        self.assertEqual(issues, [])
        self.assertCountEqual(paths, [self.repo, nested])
        self.assertIsInstance(DEV.get_dir_size(self.repo), int)
        status, out, err = self.run_inventory()
        self.assertEqual((status, err), (0, ''))
        self.assertIn('No large .git', out)

    def test_threshold_top_ten_and_all_match_subtotal(self):
        for i in range(11):
            (self.root / f'project{i:02d}' / '.git').mkdir(parents=True)
        with patch.object(DEV, 'get_dir_size', side_effect=lambda path:
                          (10 if path == self.repo else 11) * MIB):
            status, out, err = self.run_inventory()
        self.assertEqual((status, err), (0, ''))
        self.assertIn('Found 11', out)
        self.assertIn('121.0 MB', out)
        self.assertIn('project09', out)
        self.assertNotIn('project10', out)

    def test_timeout_measures_only_terminated_records_and_escapes_display(self):
        expired = subprocess.TimeoutExpired(['find'], 30, output=self.record + self.record[:-1])
        with patch.object(DEV.subprocess, 'run', side_effect=expired), \
             patch.object(DEV, 'get_dir_size', return_value=11 * MIB) as measure:
            status, out, err = self.run_inventory()
        self.assertEqual(measure.call_args_list, [call(self.repo)])
        self.assertEqual(status, 1)
        self.assertIn('timed out', err)
        self.assertIn('incomplete path', err)
        self.assertIn(r'code/ line\nbreak\t /.git', out)
        self.assertIn('Known lower bound (incomplete)', out)
        self.assertNotIn(str(self.home), out)
        self.assertNotIn('Git history:', out)

    def test_partial_find_keeps_other_roots_and_reports_unknown_sizes(self):
        app = self.home / 'src' / 'other' / '.git'
        app.mkdir(parents=True)
        finds = [subprocess.CompletedProcess([], 0, os.fsencode(app) + b'\0'),
                 subprocess.CompletedProcess([], 1, self.record)]
        with patch.object(DEV.subprocess, 'run', side_effect=finds), \
             patch.object(DEV, 'get_dir_size', side_effect=[12 * MIB, None]):
            status, out, err = self.run_inventory()
        self.assertEqual(status, 1)
        self.assertIn('src/other/.git', out)
        self.assertIn('12.0 MB', out)
        self.assertIn('find exited 1', err)
        self.assertIn('could not measure', err)

    def test_incomplete_empty_find_never_claims_clean(self):
        for failure in [FileNotFoundError(), subprocess.TimeoutExpired(['find'], 30),
                        subprocess.CompletedProcess([], 1, b''),
                        subprocess.CompletedProcess([], 0, self.record[:-1])]:
            with self.subTest(failure=failure), \
                 patch.object(DEV.subprocess, 'run', side_effect=[failure]), \
                 patch.object(DEV, 'get_dir_size') as measure:
                status, out, err = self.run_inventory()
                measure.assert_not_called()
                self.assertEqual(status, 1)
                self.assertIn('INCOMPLETE SCAN', err)
                self.assertIn('unknown', out)
                self.assertNotIn('No large .git', out)

    def test_inaccessible_or_linked_root_is_not_searched(self):
        link = self.home / 'src'
        link.symlink_to(self.root)
        with patch.object(DEV.subprocess, 'run') as run:
            self.assertTrue(DEV.find_git_dirs(link)[1])
            with patch.object(Path, 'lstat', side_effect=PermissionError()):
                self.assertTrue(DEV.find_git_dirs(self.root)[1])
            run.assert_not_called()

    def test_du_handles_binary_names_and_distinguishes_unknown_from_zero(self):
        for failure in [PermissionError(), subprocess.TimeoutExpired(['du'], 30),
                        subprocess.CompletedProcess([], 1, b'42\tpartial'),
                        subprocess.CompletedProcess([], 0, b''),
                        subprocess.CompletedProcess([], 0, b'-1\tinvalid')]:
            with self.subTest(failure=failure), patch.object(DEV.subprocess, 'run', side_effect=[failure]):
                self.assertIsNone(DEV.get_dir_size(self.repo))
        for size in (0, 42):
            result = subprocess.CompletedProcess([], 0, str(size).encode() + b'\tinvalid\xff\n')
            with patch.object(DEV.subprocess, 'run', return_value=result):
                self.assertEqual(DEV.get_dir_size(self.repo), size * 1024)

    def test_failed_cache_measurement_also_marks_incomplete(self):
        status, _, err = self.run_inventory(cache=None)
        self.assertEqual(status, 1)
        self.assertIn('INCOMPLETE SCAN (package cache', err)


if __name__ == '__main__':
    unittest.main()
