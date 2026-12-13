"""Exercise the developer report with a disposable home and simulated tools."""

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
             patch.object(DEV, 'check_docker', return_value=DEV.DockerReport()), \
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
        self.assertIn('121.0 MiB', out)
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
        self.assertIn('12.0 MiB', out)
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


class DockerReportTests(unittest.TestCase):
    def setUp(self):
        self.images = ('docker', 'images', '--no-trunc', '-q')
        self.summary = ('docker', 'system', 'df', '--format', '{{json .}}')
        self.containers = ('docker', 'ps', '-a', '-q')
        self.exited = ('docker', 'ps', '-a', '-f', 'status=exited', '-q')
        self.volumes = ('docker', 'volume', 'ls', '-q')
        self.builder = ('docker', 'buildx', 'du')
        self.outputs = {
            ('docker', 'info'): 'ok',
            self.images: 'shared\nshared\nother',
            self.summary: '{"Type":"Images","Size":"1.2GB","Reclaimable":"1GB (83%)"}\n'
                          '{"Type":"Containers","Size":"3GB"}',
            self.containers: 'one\ntwo',
            self.exited: '',
            self.volumes: 'first\nsecond',
            self.builder: 'Reclaimable: 30MB\nTotal: 2.5GB',
        }

    def report(self, installed=True):
        out, err = io.StringIO(), io.StringIO()
        # No command outside this allowlist is ever run.
        with patch('shutil.which', return_value='docker' if installed else None), \
             patch.object(DEV, 'run_command', side_effect=lambda args: self.outputs[tuple(args)]) as commands, \
             patch.object(DEV, 'check_homebrew', return_value=0), \
             patch.object(DEV, 'check_npm', return_value=0), \
             patch.object(DEV, 'check_pip', return_value=0), \
             patch.object(DEV, 'check_old_git_repos', return_value=0), \
             redirect_stdout(out), redirect_stderr(err):
            status = DEV.main()
        return status, out.getvalue(), err.getvalue(), commands.call_count

    def test_units_are_explicit_and_cover_small_and_large_images(self):
        for text, expected in (
            ('0B', 0), ('999B', 999), ('1.25kB', 1250), ('2 KB', 2000),
            ('42.7MB', 42_700_000), ('1.2GB', 1_200_000_000),
            ('0.5TB', 500_000_000_000), ('1PB', 10**15),
            ('1.5 KiB', 1536), ('3MiB', 3 * MIB), ('2.5GiB', 5 * 2**29),
            ('4TiB', 4 * 2**40), ('2PiB', 2 * 2**50),
        ):
            with self.subTest(text=text):
                self.assertEqual(DEV.docker_bytes(text), expected)
        for invalid in (None, [], 0, True, 'N/A', 'nanGB', '-1GB', '2', '1Gb', '1.2GB (80%)',
                        '1e6MB', '9' * 200 + 'GB', '1GB\n2GB'):
            with self.subTest(invalid=invalid):
                self.assertIsNone(DEV.docker_bytes(invalid))

    def test_counts_unique_ids_and_keeps_builder_allocation_separate(self):
        status, report, err, calls = self.report()
        self.assertEqual((status, err, calls), (0, '', len(self.outputs)))
        self.assertIn('Distinct image IDs   2', report)
        self.assertIn('1.2GB', report)
        self.assertIn('1.1 GiB', report)
        self.assertIn('2.5GB', report)
        self.assertIn('2 total, 0 exited', report)
        self.assertIn('host release unknown', report)
        self.assertNotIn('83%', report)
        self.assertNotIn('prune', report)
        self.assertNotIn('Cleanup command', report)

    def test_empty_image_list_still_checks_engine_usage(self):
        self.outputs[self.images] = ''
        self.outputs[self.summary] = '{"Type":"Images","Size":"2TB"}'
        status, report, err, _ = self.report()
        self.assertEqual((status, err), (0, ''))
        self.assertIn('Distinct image IDs   0', report)
        self.assertIn('2TB', report)
        self.outputs[self.summary] = '{"Type":"Images","Size":"0B"}'
        status, report, err, _ = self.report()
        self.assertEqual((status, err), (0, ''))
        self.assertIn('0.0 B', report)

    def test_absence_is_skipped_but_a_failed_command_is_incomplete(self):
        status, report, err, calls = self.report(installed=False)
        self.assertEqual((status, err, calls), (0, '', 0))
        self.assertIn('skipped', report)
        for args in self.outputs:
            with self.subTest(args=args), patch.dict(self.outputs, {args: None}):
                status, report, err, _ = self.report()
                self.assertEqual(status, 1)
                self.assertIn('INCOMPLETE SCAN (Docker', err)
                self.assertIn('Unknown', report)
                if args == self.exited:
                    self.assertNotIn('0 exited', report)
                    self.assertIn('1.2GB', report)

    def test_malformed_output_never_becomes_a_zero_or_a_sum(self):
        for malformed in ('', 'not json', '[]', 'null', '{"Type":"Containers","Size":"1GB"}',
                          self.outputs[self.summary] + '\n' + self.outputs[self.summary],
                          '{"Type":"Images","Size":null}', '{"Type":"Images","Size":"N/A"}'):
            with self.subTest(malformed=malformed), patch.dict(self.outputs, {self.summary: malformed}):
                status, report, err, _ = self.report()
                self.assertEqual(status, 1)
                self.assertIn('Unknown', report)
                self.assertNotIn('0.0 B', report)
                self.assertIn('INCOMPLETE', err)
        for value in ('Reclaimable: 9GB', 'Total: bad', 'Total: 1GB\nTotal: 2GB'):
            with self.subTest(value=value), patch.dict(self.outputs, {self.builder: value}):
                status, report, err, _ = self.report()
                self.assertEqual(status, 1)
                self.assertIn('1.2GB', report)
                self.assertIn('Unknown', report)

    def test_unreadable_subprocess_output_does_not_echo_details(self):
        for error in (PermissionError('marker'), UnicodeDecodeError('utf-8', b'\xff', 0, 1, 'marker'),
                      subprocess.TimeoutExpired('fixture', 1)):
            out = io.StringIO()
            with patch.object(DEV.subprocess, 'run', side_effect=error), redirect_stderr(out):
                self.assertIsNone(DEV.run_command(['docker', 'info']))
            self.assertEqual(out.getvalue(), '')


class PackageCacheTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.cache = self.home / 'sample cache '
        self.cache.mkdir()

    def measure(self, checker, result, size=0):
        out = io.StringIO()
        with patch('shutil.which', return_value='fixture'), \
             patch.object(Path, 'home', return_value=self.home), \
             patch.object(DEV, 'run_command', return_value=result) as command, \
             patch.object(DEV, 'get_dir_size', return_value=size) as du, \
             redirect_stdout(out):
            value = checker()
        return value, out.getvalue(), command, du

    def test_approved_manager_queries_and_zero_measurement(self):
        for checker, expected in (
            (DEV.check_homebrew, ['brew', '--cache']),
            (DEV.check_npm, ['npm', 'config', 'get', 'cache']),
            (DEV.check_pip, ['pip3', 'cache', 'dir']),
        ):
            with self.subTest(command=expected):
                value, text, command, du = self.measure(checker, str(self.cache))
                self.assertEqual(value, 0)
                command.assert_called_once_with(expected)
                du.assert_called_once_with(self.cache)
                self.assertIn('0.0 B', text)
                self.assertNotIn('cleanup', text.lower())
                self.assertNotIn('purge', text.lower())

    def test_unknown_ambiguous_or_overbroad_paths_never_reach_du(self):
        link = self.home / 'alias'
        link.symlink_to(self.cache)
        file = self.home / 'file'
        file.touch()
        for result in (None, '', 'undefined', 'relative', '-x', 'a\0b', str(self.home),
                       str(self.home.parent), str(self.home.anchor), str(link), str(file),
                       str(self.cache) + '\nextra', str(self.cache) + '\n', str(self.cache / '..')):
            with self.subTest(path=result):
                size, text, _, du = self.measure(DEV.check_npm, result)
                self.assertIsNone(size)
                self.assertIn('Unknown', text)
                du.assert_not_called()

    def test_absent_path_and_permissions_are_distinct(self):
        size, text, _, du = self.measure(DEV.check_homebrew, str(self.home / 'absent'))
        self.assertEqual(size, 0)
        self.assertIn('absent', text)
        du.assert_not_called()

        with patch.object(Path, 'lstat', side_effect=PermissionError('marker')):
            size, text, _, du = self.measure(DEV.check_pip, str(self.cache))
        self.assertIsNone(size)
        self.assertIn('Unknown', text)
        self.assertNotIn('marker', text)
        du.assert_not_called()

    def test_missing_tools_skipped_and_pip_fallback_is_measured(self):
        out = io.StringIO()
        with patch('shutil.which', side_effect=lambda name: name if name == 'pip' else None), \
             patch.object(Path, 'home', return_value=self.home), \
             patch.object(DEV, 'run_command', return_value=str(self.cache)) as command, \
             patch.object(DEV, 'get_dir_size', return_value=MIB) as du, \
             redirect_stdout(out):
            self.assertEqual(DEV.check_npm(), 0)
            self.assertEqual(DEV.check_homebrew(), 0)
            self.assertEqual(DEV.check_pip(), MIB)
        self.assertEqual(out.getvalue().count('skipped'), 2)
        command.assert_called_once_with(['pip', 'cache', 'dir'])
        du.assert_called_once_with(self.cache)

    def test_partial_results_survive_both_docker_and_cache_failures(self):
        out, err = io.StringIO(), io.StringIO()
        with patch('shutil.which', return_value='fixture'), \
             patch.object(Path, 'home', return_value=self.home), \
             patch.object(DEV, 'run_command', side_effect=[None, str(self.cache), None, 'relative']), \
             patch.object(DEV, 'get_dir_size', return_value=2 * MIB) as du, \
             patch.object(DEV, 'check_old_git_repos', return_value=11 * MIB), \
             redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(DEV.main(), 1)
        du.assert_called_once_with(self.cache)
        self.assertIn('2.0 MiB', out.getvalue())
        self.assertIn('11.0 MiB', out.getvalue())
        self.assertIn('INCOMPLETE SCAN (Docker', err.getvalue())
        self.assertIn('INCOMPLETE SCAN (package cache', err.getvalue())

    def test_command_preserves_spaces_and_detectable_newlines_in_paths(self):
        raw = str(self.cache)
        for path in (raw, raw + '\n'):
            result = subprocess.CompletedProcess([], 0, stdout=path + '\n')
            with patch.object(DEV.subprocess, 'run', return_value=result):
                self.assertEqual(DEV.run_command(['brew', '--cache']), path)


if __name__ == '__main__':
    unittest.main()
