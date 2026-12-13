#!/usr/bin/env python3
"""
List unmatched application data directories for manual review.

This script identifies directories in ~/Library that may belong to
uninstalled applications.

Usage:
    uv run scripts/find_app_remnants.py [--min-size SIZE]

Read scope:
- /Applications and ~/Applications
- ~/Library/Application Support, Containers, Preferences, and
  Saved Application State

Run only after that complete fixed scope is approved.

Options:
    --min-size    Minimum size in MiB to report (default: 10)
"""

import argparse
import os
import plistlib
import stat
import subprocess
import sys
from pathlib import Path

SYSTEM_APPS = Path('/Applications')


def format_size(bytes_size):
    """Convert bytes to human-readable format."""
    for unit in ['B', 'KB', 'MB', 'GB', 'TB']:
        if bytes_size < 1024.0:
            return f"{bytes_size:.1f} {unit}"
        bytes_size /= 1024.0
    return f"{bytes_size:.1f} PB"


def get_dir_size(path):
    """Return allocated bytes, or None if du could not measure the whole path."""
    try:
        result = subprocess.run(['du', '-sk', path], capture_output=True, timeout=30, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None

    # du also echoes the filename, which need not be valid UTF-8 or a single line.
    fields = result.stdout.split(maxsplit=1)
    if result.returncode or not fields or not fields[0].isdigit():
        return None
    return int(fields[0]) * 1024


def get_bundle_identifier(app_path):
    """Read CFBundleIdentifier from an app bundle when available."""
    contents = app_path / 'Contents'
    info_plist = contents / 'Info.plist'
    try:
        if (not stat.S_ISDIR(app_path.lstat().st_mode)
                or not stat.S_ISDIR(contents.lstat().st_mode)
                or not stat.S_ISREG(info_plist.lstat().st_mode)):
            return None
        with info_plist.open('rb') as f:
            info = plistlib.load(f)
    except Exception:
        return None

    bundle_id = info.get('CFBundleIdentifier') if isinstance(info, dict) else None
    if isinstance(bundle_id, str) and bundle_id.strip():
        return bundle_id.strip()
    return None


def _empty_installed_apps():
    return {
        'names': set(),
        'bundle_ids': set(),
        'issues': [],
    }


def _add_app_bundle(installed_apps, app_path):
    installed_apps['names'].add(app_path.stem)
    bundle_id = get_bundle_identifier(app_path)
    if bundle_id:
        installed_apps['bundle_ids'].add(bundle_id)
    else:
        installed_apps['issues'].append(f'unknown bundle identifier for {app_path.name!r}')


def _matches_bundle_identifier(dir_name, bundle_id):
    dir_lower = dir_name.lower()
    bundle_lower = bundle_id.lower()
    if dir_lower == bundle_lower or dir_lower.startswith(bundle_lower + '.'):
        return True

    return normalize_name(dir_name) == normalize_name(bundle_id)


def directory_entries(root, issues):
    """List one level only. An absent optional directory is a normal case."""
    try:
        mode = root.lstat().st_mode
    except FileNotFoundError:
        if root == SYSTEM_APPS:
            issues.append("missing system Applications directory")
        return
    except OSError:
        issues.append(f'cannot inspect {str(root)!r}')
        return
    if not stat.S_ISDIR(mode):
        issues.append(f'skipped non-directory or linked root {str(root)!r}')
        return
    try:
        with os.scandir(root) as entries:
            yield from entries
    except OSError:
        issues.append(f'cannot finish reading {str(root)!r}')


def get_installed_apps():
    """Collect top-level bundles within the two approved application roots."""
    apps = _empty_installed_apps()
    for root in (SYSTEM_APPS, Path.home() / 'Applications'):
        for entry in directory_entries(root, apps['issues']):
            app = Path(entry.path)
            if app.suffix.lower() == '.app':
                _add_app_bundle(apps, app)
    return apps


def normalize_name(name):
    """
    Normalize app name for matching.

    Examples:
        'Google Chrome' -> 'googlechrome'
        'com.apple.Safari' -> 'applesafari'
    """
    name = name.casefold()
    # Remove common prefixes
    for prefix in ['com.', 'org.', 'net.', 'io.']:
        name = name.removeprefix(prefix)

    # Remove non-alphanumeric
    return ''.join(c for c in name if c.isalnum())


def matches_known_app(dir_name, installed):
    """A positive match excludes a path. A mismatch cannot establish ownership."""
    norm_dir = normalize_name(dir_name)

    if not norm_dir:
        return False
    for bundle_id in installed['bundle_ids']:
        if _matches_bundle_identifier(dir_name, bundle_id):
            return True

    for app in installed['names']:
        norm_app = normalize_name(app)
        if norm_app and (norm_app in norm_dir or norm_dir in norm_app):
            return True

    # System/common directories to always keep
    system_dirs = {
        'apple', 'safari', 'finder', 'mail', 'messages', 'notes',
        'photos', 'music', 'calendar', 'contacts', 'reminders',
        'preferences', 'cookies', 'webkit', 'coredata',
        'cloudkit', 'icloud', 'appstore', 'systemmigration'
    }

    return any(sys_dir in norm_dir for sys_dir in system_dirs)


def analyze_library_dir(library_path, min_size_bytes, installed_apps, issues):
    """Measure unmatched directories and retain incomplete observations."""
    results = []
    for entry in directory_entries(library_path, issues):
        try:
            if not entry.is_dir(follow_symlinks=False):
                continue
        except OSError:
            issues.append(f'cannot inspect {entry.path!r}')
            continue
        if matches_known_app(entry.name, installed_apps):
            continue
        size = get_dir_size(entry.path)
        if size is None:
            issues.append(f'unknown size for {entry.path!r}')
        elif size >= min_size_bytes:
            results.append((entry.name, size))

    return sorted(results, key=lambda item: (-item[1], item[0]))


def main():
    parser = argparse.ArgumentParser(description='Review unmatched application directories')
    parser.add_argument('--min-size', type=int, default=10,
                        help='Minimum size in MiB to report (default 10)')
    args = parser.parse_args()
    if args.min_size < 0:
        parser.error('--min-size must be non-negative')
    min_size_bytes = args.min_size * 1024 * 1024

    print("🔍 Application data for manual review")
    print("Matching uses top-level applications in /Applications and ~/Applications only.")
    print("Unmatched directories may still belong to installed apps or shared services.")
    installed = get_installed_apps()
    issues = list(installed['issues'])
    print(f"Found {len(installed['names'])} names and {len(installed['bundle_ids'])} bundle identifiers")
    if issues:
        print("Application inventory incomplete. Ownership remains unknown.")

    library = Path.home() / 'Library'
    total_size = count = 0
    try:
        linked = stat.S_ISLNK(library.lstat().st_mode)
    except FileNotFoundError:
        linked = False
    except OSError:
        linked = True
    if linked:
        issues.append('cannot verify Library as an unlinked directory')
    else:
        for category in ('Application Support', 'Containers', 'Preferences', 'Saved Application State'):
            print(f"\n📂 Library/{category}", flush=True)
            entries = analyze_library_dir(library / category, min_size_bytes, installed, issues)
            for name, size in entries:
                print(f"   {name!r}  {format_size(size)}")
                count += 1
                total_size += size

    if issues:
        print("INCOMPLETE SCAN", file=sys.stderr)
        for issue in issues:
            print(f"   - {issue}", file=sys.stderr)
    print(f"\nMeasured directories shown: {count}")
    subtotal = "unknown" if issues and not count else format_size(total_size)
    print(f"Path-accounted subtotal for displayed entries: {subtotal}")
    print("Physical space release is unknown. Keep data until ownership and use are verified.")
    print("Any cleanup proposal requires the skill's impact and confirmation gates.")
    return 1 if issues else 0


if __name__ == '__main__':
    sys.exit(main())
