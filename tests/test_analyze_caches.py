#!/usr/bin/env python3

import importlib.util
import io
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch


SCRIPT_PATH = Path(__file__).resolve().parents[1] / 'scripts' / 'analyze_caches.py'
SPEC = importlib.util.spec_from_file_location('analyze_caches', SCRIPT_PATH)
CACHES = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(CACHES)


class MeasurementTests(unittest.TestCase):
    def measure(self, result):
        stderr = io.StringIO()
        with patch.object(CACHES.subprocess, 'run') as run, redirect_stderr(stderr):
            if isinstance(result, Exception):
                run.side_effect = result
            else:
                run.return_value = result
            size = CACHES.get_dir_size('/fixture/cache')
        return size, stderr.getvalue(), run

    def test_success_including_zero_is_a_measurement(self):
        for kb in (0, 2048):
            with self.subTest(kb=kb):
                size, diagnostic, run = self.measure(
                    subprocess.CompletedProcess([], 0, f'{kb}\t/fixture/cache\n', '')
                )
                self.assertEqual(kb * 1024, size)
                self.assertEqual('', diagnostic)
                run.assert_called_once_with(
                    ['du', '-sk', '/fixture/cache'], capture_output=True,
                    timeout=30,
                )

    def test_nonzero_partial_output_is_unknown_with_permission_diagnostic(self):
        size, diagnostic, _ = self.measure(subprocess.CompletedProcess(
            [], 1, '1536\t/fixture/cache\n', 'du: Permission denied',
        ))
        self.assertIsNone(size)
        for text in ('unknown', '/fixture/cache', 'exited 1', 'Permission denied', '1536'):
            self.assertIn(text, diagnostic)

    def test_timeout_is_unknown_and_preserves_partial_output(self):
        size, diagnostic, _ = self.measure(subprocess.TimeoutExpired(
            ['du'], 30, output=b'8192\t/fixture/cache', stderr=b'interrupted',
        ))
        self.assertIsNone(size)
        for text in ('unknown', 'timed out after 30s', '8192', 'interrupted'):
            self.assertIn(text, diagnostic)

    def test_malformed_empty_and_negative_outputs_are_unknown(self):
        for output in ('garbage\t/fixture/cache', '', '-1\t/fixture/cache'):
            with self.subTest(output=output):
                size, diagnostic, _ = self.measure(subprocess.CompletedProcess([], 0, output, ''))
                self.assertIsNone(size)
                self.assertIn('invalid du output', diagnostic)

    def test_successful_output_must_belong_to_the_requested_path(self):
        for output in (b'1024', b'7\t/other\n', b'7\t/fixture/cache\n9\t/other\n',
                       b'1_000\t/fixture/cache\n', b'1\t\xff\n'):
            with self.subTest(output=output):
                size, diagnostic, _ = self.measure(subprocess.CompletedProcess([], 0, output, b''))
                self.assertIsNone(size)
                self.assertIn('invalid du output', diagnostic)

    def test_raw_filename_bytes_and_embedded_line_breaks_are_preserved(self):
        raw = b'/fixture/caches/odd \tline\n\xff'
        response = subprocess.CompletedProcess([], 0, b'17\t' + raw + b'\n', b'')
        with patch.object(CACHES.subprocess, 'run', return_value=response):
            self.assertEqual(17 * 1024, CACHES.get_dir_size(os.fsdecode(raw)))

    def test_decoder_failure_is_unknown_even_before_subprocess_returns(self):
        size, diagnostic, _ = self.measure(UnicodeDecodeError('utf8', b'\xff', 0, 1, 'fixture'))
        self.assertIsNone(size)
        self.assertIn('unknown', diagnostic)

    def test_execution_error_is_unknown(self):
        size, diagnostic, _ = self.measure(PermissionError('execution denied'))
        self.assertIsNone(size)
        self.assertIn('execution denied', diagnostic)


class ScanTests(unittest.TestCase):
    def test_threshold_does_not_hide_unknown_and_sort_preserves_known_values(self):
        with tempfile.TemporaryDirectory() as root:
            for name in ('zero', 'small', 'large', 'failed'):
                Path(root, name).mkdir()
            sizes = {'zero': 0, 'small': 1024, 'large': 2048, 'failed': None}
            with patch.object(CACHES, 'get_dir_size', side_effect=lambda p: sizes[Path(p).name]):
                rows = CACHES.analyze_cache_dir(root, 2000)
                self.assertEqual([('large', 2048), ('failed', None)], [(n, s) for n, _, s in rows])
                zero_rows = CACHES.analyze_cache_dir(root, 0)
                self.assertIn(('zero', 0), [(n, s) for n, _, s in zero_rows])

    def test_denied_scan_root_is_unknown_rather_than_empty(self):
        stderr = io.StringIO()
        with patch.object(CACHES.os, 'scandir', side_effect=PermissionError('denied')), redirect_stderr(stderr):
            rows = CACHES.analyze_cache_dir('/fixture/Caches', 10**12)
        self.assertEqual([('Caches', '/fixture/Caches', None)], rows)
        self.assertIn('/fixture/Caches', stderr.getvalue())
        self.assertIn('denied', stderr.getvalue())

    def test_missing_root_is_observed_absence(self):
        with patch.object(CACHES.os, 'scandir', side_effect=FileNotFoundError()):
            self.assertEqual([], CACHES.analyze_cache_dir('/fixture/absent', 0))

    def test_interrupted_scan_keeps_known_rows_and_marks_root_unknown(self):
        entry = MagicMock(name='entry')
        entry.name, entry.path = 'known', '/fixture/Caches/known'
        entry.is_dir.return_value = True

        def interrupted():
            yield entry
            raise PermissionError('iteration denied')

        entries = MagicMock()
        entries.__iter__.side_effect = interrupted
        stderr = io.StringIO()
        with patch.object(CACHES.os, 'scandir', return_value=entries), \
                patch.object(CACHES, 'get_dir_size', return_value=2048), redirect_stderr(stderr):
            rows = CACHES.analyze_cache_dir('/fixture/Caches', 0)
        self.assertEqual([('known', '/fixture/Caches/known', 2048),
                          ('Caches', '/fixture/Caches', None)], rows)
        self.assertIn('iteration denied', stderr.getvalue())

    def test_developer_cache_unknown_survives_filter_and_deduplication(self):
        with tempfile.TemporaryDirectory() as root:
            outside = Path(root, 'uv')
            outside.mkdir()
            inside = os.path.expanduser('~/Library/Caches/in-scope')
            specs = [('uv', str(outside), None), ('uv-alias', str(outside), None),
                     ('already-covered', inside, None)]
            with patch.object(CACHES, 'resolve_dev_cache_paths', return_value=specs), \
                    patch.object(CACHES, 'get_dir_size', return_value=None) as measure:
                rows, unresolved = CACHES.analyze_xdg_dev_caches(10**12)
            self.assertEqual([('uv', str(outside), None)], rows)
            self.assertEqual([], unresolved)
            measure.assert_called_once_with(str(outside))

    def test_directory_aliases_use_the_same_device_and_inode(self):
        with tempfile.TemporaryDirectory() as root:
            target = Path(root, 'shared')
            target.mkdir()
            specs = [('one', str(target), None), ('two', str(target).upper(), None)]
            with patch.object(CACHES, 'resolve_dev_cache_paths', return_value=specs), \
                    patch.object(CACHES.os, 'stat', return_value=target.stat()), \
                    patch.object(CACHES, 'get_dir_size', return_value=123) as measure:
                rows, unresolved = CACHES.analyze_xdg_dev_caches(0)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0][2], 123)
            self.assertEqual(unresolved, [])
            measure.assert_called_once()

    def test_developer_lookups_distinguish_colored_paths_and_ambiguous_results(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {'HOME': root}, clear=True):
            cache = str(Path(root, 'directory with spaces'))
            output = subprocess.CompletedProcess([], 0, f'\x1b[33m{cache}\x1b[0m\n', '')
            ambiguous = subprocess.CompletedProcess([], 0, f'{cache}\n{cache}\n', '')
            for failure in (ambiguous, UnicodeDecodeError('utf8', b'\xff', 0, 1, 'fixture')):
                with patch.object(CACHES.subprocess, 'run', side_effect=[output, failure]):
                    specs = CACHES.resolve_dev_cache_paths()
                self.assertEqual(specs[0][1:], (cache, None))
                self.assertIsNotNone(specs[1][2])

    def test_developer_path_permission_failure_is_unknown(self):
        stderr = io.StringIO()
        with patch.object(CACHES, 'resolve_dev_cache_paths', return_value=[('uv', '/fixture/uv', None)]), \
                patch.object(CACHES.os, 'stat', side_effect=PermissionError('path denied')), \
                redirect_stderr(stderr):
            rows, unresolved = CACHES.analyze_xdg_dev_caches(0)
        self.assertEqual([('uv', '/fixture/uv', None)], rows)
        self.assertEqual([], unresolved)
        self.assertIn('path denied', stderr.getvalue())

    def test_nested_developer_paths_are_counted_once_in_either_order(self):
        with tempfile.TemporaryDirectory() as root:
            parent = Path(root, 'cache')
            child = parent / 'inner'
            sibling = Path(root, 'cache-other')
            child.mkdir(parents=True)
            sibling.mkdir()
            paths = [('inner', str(child), None), ('parent', str(parent), None),
                     ('sibling', str(sibling), None)]
            for specs in (paths, paths[::-1]):
                with self.subTest(specs=specs), \
                        patch.object(CACHES, 'resolve_dev_cache_paths', return_value=specs), \
                        patch.object(CACHES, 'get_dir_size', return_value=10) as measure:
                    rows, unresolved = CACHES.analyze_xdg_dev_caches(0)
                    self.assertEqual({name for name, _, _ in rows}, {'parent', 'sibling'})
                    self.assertEqual(20, sum(row[2] for row in rows))
                    self.assertEqual(measure.call_count, 2)
                    self.assertEqual(unresolved, [])

    def test_failed_parent_does_not_hide_a_measurable_child(self):
        with tempfile.TemporaryDirectory() as root:
            parent = Path(root, 'tool')
            child = parent / 'inside'
            child.mkdir(parents=True)
            specs = [('child', str(child), None), ('parent', str(parent), None)]
            with patch.object(CACHES, 'resolve_dev_cache_paths', return_value=specs), \
                    patch.object(CACHES, 'get_dir_size', side_effect=lambda p: None if p == str(parent) else 12):
                rows, unresolved = CACHES.analyze_xdg_dev_caches(0)
        self.assertEqual([('child', str(child), 12), ('parent', str(parent), None)], rows)
        self.assertEqual([], unresolved)

    def test_developer_roots_cannot_expand_scan_scope_or_repeat_logs(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {'HOME': root}):
            logs = Path(root, 'Library/Logs/app')
            logs.mkdir(parents=True)
            unverified = Path(root, 'fallback')
            unverified.mkdir()
            specs = [('home', root, None), ('log', str(logs), None), ('relative', 'cache', None),
                     ('missing', None, 'no path'), ('guessed', str(unverified), 'unconfirmed')]
            with patch.object(CACHES, 'resolve_dev_cache_paths', return_value=specs), \
                    patch.object(CACHES, 'get_dir_size') as measure:
                rows, unresolved = CACHES.analyze_xdg_dev_caches(0)
            self.assertEqual(rows, [])
            self.assertEqual({name for name, _, _ in unresolved}, {'home', 'relative', 'missing', 'guessed'})
            measure.assert_not_called()

    def test_symlinks_are_not_measured_as_the_target_directory(self):
        with tempfile.TemporaryDirectory() as root:
            base = Path(root, 'Caches')
            target = Path(root, 'target')
            base.mkdir()
            target.mkdir()
            link = base / 'redirect'
            link.symlink_to(target, target_is_directory=True)
            with patch.object(CACHES, 'get_dir_size') as measure, redirect_stderr(io.StringIO()):
                rows = CACHES.analyze_cache_dir(str(base), 10**10)
                self.assertEqual(rows, [('redirect', str(link), None)])
                with patch.object(CACHES, 'resolve_dev_cache_paths',
                                  return_value=[('redirect', str(link), None)]):
                    rows, unresolved = CACHES.analyze_xdg_dev_caches(0)
            self.assertEqual(rows, [])
            self.assertIn('link', unresolved[0][2])
            measure.assert_not_called()


class ReportTests(unittest.TestCase):
    def invoke(self, home, args, measurement, dev_specs=(), scan=None):
        stdout, stderr = io.StringIO(), io.StringIO()
        def expand(p):
            return str(home / p[2:]) if p.startswith('~/') else str(home) if p == '~' else p

        with patch('sys.argv', ['analyze_caches.py', *args]), \
                patch.object(CACHES.os.path, 'expanduser', side_effect=expand), \
                patch.object(CACHES, 'get_dir_size', side_effect=measurement), \
                patch.object(CACHES, 'resolve_dev_cache_paths', return_value=dev_specs), \
                redirect_stdout(stdout), redirect_stderr(stderr):
            if scan is None:
                code = CACHES.main()
            else:
                with patch.object(CACHES, 'analyze_cache_dir', side_effect=scan):
                    code = CACHES.main()
        return code, stdout.getvalue(), stderr.getvalue()

    def test_mixed_user_report_is_lower_bound_and_exit_one(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root)
            for name in ('large', 'failed', 'small'):
                (home / 'Library/Caches' / name).mkdir(parents=True)
            sizes = {'large': 2 * 1024**2, 'failed': None, 'small': 1024}
            code, output, _ = self.invoke(home, ['--user-only', '--min-size', '1'], lambda p: sizes[Path(p).name])
        self.assertEqual(1, code)
        for text in ('failed', 'unknown', 'lower bound', 'Scan incomplete', '2.0 MiB'):
            self.assertIn(text, output)
        self.assertNotIn('No cache directories found', output)

    def test_successful_zero_can_be_reported_and_exit_zero(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root)
            (home / 'Library/Caches/zero').mkdir(parents=True)
            code, output, _ = self.invoke(home, ['--user-only', '--min-size', '0'], lambda p: 0)
        self.assertEqual(0, code)
        self.assertIn('zero', output)
        self.assertIn('0.0 B', output)
        self.assertNotIn('Scan incomplete', output)

    def test_unknown_logs_are_visible_and_make_user_summary_incomplete(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root)
            (home / 'Library/Logs').mkdir(parents=True)
            code, output, _ = self.invoke(home, ['--user-only'], lambda p: None)
        self.assertEqual(1, code)
        self.assertIn('User Logs:', output)
        self.assertIn('Size: unknown', output)
        self.assertIn('Known user cache/log lower bound', output)

    def test_denied_log_path_cannot_be_treated_as_missing(self):
        real_stat = CACHES.os.stat
        with tempfile.TemporaryDirectory() as root:
            home = Path(root)

            def stat_path(path, *args, **kwargs):
                if str(path) == str(home / 'Library/Logs'):
                    raise PermissionError('logs denied')
                return real_stat(path, *args, **kwargs)

            with patch.object(CACHES.os, 'stat', side_effect=stat_path):
                code, output, diagnostic = self.invoke(home, ['--user-only'], lambda p: 0)
        self.assertEqual(1, code)
        self.assertIn('Size: unknown', output)
        self.assertIn('logs denied', diagnostic)

    def test_developer_report_explains_omissions_without_counting_them(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root)
            parent = home / 'shared'
            child = parent / 'uv'
            child.mkdir(parents=True)
            specs = [('inner', str(child), None), ('outer', str(parent), None),
                     ('guess', str(home / 'guess'), 'unconfirmed')]
            calls = []

            def measure(path):
                calls.append(path)
                return 12 * 1024**2

            code, output, _ = self.invoke(home, ['--user-only', '--include-dev'], measure, specs)
        self.assertEqual(code, 1)
        self.assertEqual(calls, [str(parent)])
        self.assertIn('Overlapping paths excluded', output)
        self.assertIn(str(child), output)
        self.assertIn('unconfirmed', output)
        self.assertIn('Known developer-cache lower bound above threshold (incomplete): 12.0 MiB', output)
        self.assertNotIn('24.0 MiB', output)

    def test_nested_preserve_label_reaches_the_visible_parent_row(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root)
            user = home / 'Library/Caches/browser-cache'
            dev = home / 'shared-cache'
            for path in (user / 'tools', dev / 'nested'):
                path.mkdir(parents=True)
            specs = [('shared-cache', str(dev), None), ('uv', str(dev / 'nested'), None),
                     ('playwright', str(user / 'tools'), None)]
            code, output, _ = self.invoke(home, ['--user-only', '--include-dev'],
                                          lambda p: 15 * 1024**2, specs)
            self.assertEqual(code, 0)
            for name in ('shared-cache', 'browser-cache'):
                line = next(row for row in output.splitlines() if row.startswith(name))
                self.assertIn('keep', line)
                self.assertNotIn('rebuildable', line)

    def test_unknown_dev_cache_is_visible_and_not_summed(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root)
            for name in ('uv', 'go-build'):
                (home / name).mkdir()
            specs = [(name, str(home / name), None) for name in ('uv', 'go-build')]
            sizes = {'uv': None, 'go-build': 2 * 1024**2}
            code, output, _ = self.invoke(home, ['--user-only', '--include-dev', '--min-size', '1'],
                                          lambda p: sizes[Path(p).name], specs)
        self.assertEqual(1, code)
        self.assertIn('uv', output)
        self.assertIn('unknown', output)
        self.assertIn('keep', output)
        self.assertIn('Known developer-cache lower bound above threshold (incomplete): 2.0 MiB', output)
        self.assertNotIn('No developer caches above', output)

    def test_unresolved_dev_paths_cannot_claim_empty_complete_scan(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root)
            specs = [('uv', str(home / 'absent'), 'tool config unconfirmed')]
            code, output, _ = self.invoke(home, ['--user-only', '--include-dev'], lambda p: 0, specs)
        self.assertEqual(1, code)
        self.assertIn('paths unresolved', output)
        self.assertIn('tool config unconfirmed', output)
        self.assertIn('Scan incomplete', output)

    def test_system_unknown_is_not_hidden_after_top_ten(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root)
            known = [(f'known{i}', f'/fixture/{i}', (20 - i) * 1024**2) for i in range(12)]
            system = known + [('failed', '/fixture/failed', None)]
            code, output, _ = self.invoke(home, [], lambda p: 0, scan=[[], system])
        self.assertEqual(1, code)
        self.assertIn('/fixture/failed', output)
        self.assertIn('unknown', output)
        self.assertIn('2 more measured entries', output)
        self.assertIn('Known displayed system-cache lower bound (incomplete)', output)
        self.assertIn('155.0 MiB', output)
        self.assertIn('Known system-cache lower bound above threshold (incomplete): 174.0 MiB', output)

    def test_negative_threshold_rejected_before_any_scan(self):
        with patch('sys.argv', ['analyze_caches.py', '--min-size', '-1']), \
                patch.object(CACHES, 'analyze_cache_dir', side_effect=AssertionError('unexpected scan')), \
                redirect_stderr(io.StringIO()) as errors, redirect_stdout(io.StringIO()):
            with self.assertRaises(SystemExit) as caught:
                CACHES.main()
        self.assertEqual(caught.exception.code, 2)
        self.assertIn('non-negative', errors.getvalue())

    def test_real_cli_exit_and_diagnostics_use_isolated_fake_du(self):
        with tempfile.TemporaryDirectory() as root:
            home = Path(root)
            (home / 'Library/Caches/failed').mkdir(parents=True)
            binaries = home / 'bin'
            binaries.mkdir()
            du = binaries / 'du'
            du.write_text(f'#!{sys.executable}\nimport sys\nprint("4096\\t" + sys.argv[-1])\n'
                          'print("fixture Permission denied", file=sys.stderr)\nsys.exit(1)\n')
            du.chmod(0o755)
            env = {**os.environ, 'HOME': str(home), 'PATH': str(binaries)}
            result = subprocess.run([sys.executable, str(SCRIPT_PATH), '--user-only'],
                                    env=env, text=True, capture_output=True, timeout=10)
        self.assertEqual(1, result.returncode)
        self.assertIn('unknown', result.stdout)
        self.assertIn('Scan incomplete', result.stdout)
        self.assertIn('fixture Permission denied', result.stderr)
        self.assertIn('4096', result.stderr)
        self.assertNotIn('No cache directories found', result.stdout)


if __name__ == '__main__':
    unittest.main()
