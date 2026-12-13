#!/usr/bin/env python3
"""
Report observed development allocations within an approved scope.

Checks:
- Docker (images, containers, volumes, build cache)
- Homebrew cache
- npm cache
- pip cache
- Large .git directories in common project roots

Usage:
    uv run scripts/analyze_dev_env.py

Read scope:
- Docker daemon metadata and package-manager cache roots
- Existing ~/Projects, ~/workspace, ~/dev, ~/src, and ~/code trees, searched
  up to depth 3 for .git directories

Run only after that complete fixed scope is approved. For a narrower task,
use the dedicated commands/reference instead of this aggregate helper.
"""

import json
import os
import re
import shutil
import stat
import subprocess
import sys
from decimal import Decimal, localcontext
from pathlib import Path
from typing import NamedTuple, Optional


def format_size(bytes_size):
    """Convert bytes to human-readable format."""
    if bytes_size is None:
        return "Unknown"
    for unit in ['B', 'KiB', 'MiB', 'GiB', 'TiB', 'PiB', 'EiB', 'ZiB']:
        if bytes_size < 1024.0:
            return f"{bytes_size:.1f} {unit}"
        bytes_size /= 1024.0
    return f"{bytes_size:.1f} YiB"


def run_command(cmd):
    """Run command and return output, or None if error."""
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=30
        )
        if result.returncode == 0:
            return result.stdout.removesuffix('\n')
        return None
    except (OSError, UnicodeError, subprocess.TimeoutExpired):
        return None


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


def docker_bytes(value):
    """Read a rounded Docker size. Missing or malformed values are unknown."""
    if not isinstance(value, str):
        return None
    match = re.fullmatch(r'([0-9]{1,20}(?:\.[0-9]{1,12})?)[ \t]*(B|kB|[KMGTPEZY]i?B)', value.strip())
    if not match:
        return None
    amount, unit = match.groups()
    power = 0 if unit == 'B' else 'KMGTPEZY'.index(unit[0].upper()) + 1
    multiplier = 1024 if unit.endswith('iB') else 1000
    with localcontext() as ctx:
        ctx.prec = 64  # Keep the full significand even for the largest supported units.
        size = Decimal(amount) * multiplier ** power
        rounded = round(size)
    return None if size and not rounded else rounded


def image_allocation(output):
    """Accept one Images aggregate, without adding rows or reclaim estimates."""
    sizes = []
    for line in (output or '').splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            return None
        if not isinstance(row, dict) or not isinstance(row.get('Type'), str):
            return None
        if row['Type'] == 'Images':
            sizes.append(row.get('Size'))
    return sizes[0] if len(sizes) == 1 else None


def docker_list(*args):
    output = run_command(['docker', *args])
    if output is None:
        return None
    return list(dict.fromkeys(line.strip() for line in output.splitlines() if line.strip()))


def count_text(items):
    return 'Unknown' if items is None else str(len(items))


class DockerReport(NamedTuple):
    image_bytes: Optional[int] = None
    incomplete: bool = False


def check_docker():
    """Report separate Docker observations without estimating APFS savings."""
    print("\n🐳 Docker Resources")
    print("=" * 50)

    if not shutil.which('docker'):
        print("   Docker CLI not found on PATH, skipped")
        return DockerReport()
    if not run_command(['docker', 'info']):
        print("   Unknown (cannot read Docker engine metadata)")
        return DockerReport(incomplete=True)

    images = docker_list('images', '--no-trunc', '-q')
    print(f"\n📦 Distinct image IDs   {count_text(images)}")
    # Even an empty tag listing can coexist with allocated engine layers.
    raw = image_allocation(run_command(['docker', 'system', 'df', '--format', '{{json .}}']))
    image_bytes = docker_bytes(raw)
    if image_bytes is None:
        print("   Engine-reported image allocation   Unknown")
    else:
        print(f"   Engine-reported image allocation   {raw.strip()} (about {format_size(image_bytes)})")
    print("   Host physical release is unknown. Image layers can be shared.")

    containers = docker_list('ps', '-a', '-q')
    exited = docker_list('ps', '-a', '-f', 'status=exited', '-q')
    print(f"\n📦 Containers   {count_text(containers)} total, {count_text(exited)} exited")

    volumes = docker_list('volume', 'ls', '-q')
    print(f"\n📦 Volumes   {count_text(volumes)}")
    if volumes:
        for volume in volumes[:5]:
            print(f"   - {volume!r}")
        if len(volumes) > 5:
            print(f"   ... and {len(volumes) - 5} more")

    output = run_command(['docker', 'buildx', 'du'])
    totals = [line.partition(':')[2].strip() for line in (output or '').splitlines()
              if line.strip().startswith('Total:')]
    builder = totals[0] if len(totals) == 1 else None
    builder_bytes = docker_bytes(builder)
    if builder_bytes is None:
        print("\n📦 Build cache   Unknown")
    else:
        print(f"\n📦 Build cache   {builder} (about {format_size(builder_bytes)})")
    print("   This metadata does not establish whether any object is safe to remove.")
    incomplete = any(item is None for item in
                     (images, image_bytes, containers, exited, volumes, builder_bytes))
    return DockerReport(image_bytes, incomplete)


def cache_size(label, command):
    """Measure a single reported cache root. Skip absent tools and missing directories."""
    print(f"\n📦 {label} cache")
    print("=" * 50)
    if not shutil.which(command[0]):
        print("   Tool not found on PATH, skipped")
        return 0

    raw = run_command(command)
    if not raw or any(char in raw for char in '\n\r\0'):
        print("   Unknown (no unambiguous cache path)")
        return None

    path = Path(raw)
    if not path.is_absolute() or '..' in path.parts:
        print("   Unknown (expected an absolute cache path)")
        return None
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        print("   Cache directory absent")
        return 0
    except OSError:
        print("   Unknown (cannot inspect cache directory)")
        return None

    if not stat.S_ISDIR(mode):
        print("   Unknown (expected a directory, not a file or link)")
        return None
    try:
        resolved = path.resolve(strict=True)
        home = Path.home().resolve()
    except (OSError, RuntimeError):
        print("   Unknown (cannot resolve cache directory)")
        return None
    if resolved == home or resolved in home.parents or resolved.parent == resolved:
        print("   Unknown (reported path is too broad for a cache)")
        return None

    size = get_dir_size(path)
    print(f"   Cache location   {raw!r}")
    print(f"   Cache allocation   {format_size(size)}")
    return size


def check_homebrew():
    return cache_size('Homebrew', ['brew', '--cache'])


def check_npm():
    return cache_size('npm', ['npm', 'config', 'get', 'cache'])


def check_pip():
    pip_cmd = 'pip3' if shutil.which('pip3') else 'pip'
    return cache_size('pip', [pip_cmd, 'cache', 'dir'])


def find_git_dirs(root):
    """Keep only complete path records, including when find stops early."""
    try:
        mode = root.lstat().st_mode
    except FileNotFoundError:
        return [], []
    except OSError:
        return [], ['cannot inspect root']
    if stat.S_ISLNK(mode):
        return [], ['skipped symbolic link root']
    if not stat.S_ISDIR(mode):
        return [], []

    issues = []
    try:
        result = subprocess.run(
            ['find', str(root), '-maxdepth', '3', '-type', 'd', '-name', '.git',
             '-print0', '-prune'],
            capture_output=True, timeout=30, check=False,
        )
        output = result.stdout
        if result.returncode:
            issues.append(f'find exited {result.returncode}')
    except subprocess.TimeoutExpired as exc:
        output = exc.stdout or b''
        issues.append('find timed out')
    except OSError:
        return [], ['cannot run find']

    records = output.split(b'\0')
    if records.pop():
        issues.append('incomplete path')
    return [Path(os.fsdecode(record)) for record in records if record], issues


def check_old_git_repos():
    """Report large Git directories without assuming the projects are archived."""
    print("\n📁 Git History")
    print("=" * 50)

    home = Path.home()
    git_repos = []
    issues = []
    for name in ('Projects', 'workspace', 'dev', 'src', 'code'):
        paths, problems = find_git_dirs(home / name)
        issues.extend(f'{name}: {problem}' for problem in problems)
        for path in paths:
            size = get_dir_size(path)
            if size is None:
                issues.append(f'could not measure {str(path.relative_to(home))!r}')
            elif size > 10 * 1024 * 1024:
                git_repos.append((path.relative_to(home), size))

    total_size = sum(size for _, size in git_repos)
    if issues:
        print("INCOMPLETE SCAN (Git history)", file=sys.stderr)
        for issue in issues:
            print(f"   - {issue}", file=sys.stderr)

    if git_repos:
        git_repos.sort(key=lambda item: (-item[1], item[0]))
        print(f"   Found {len(git_repos)} .git directories > 10 MiB")
        print("\n   Top 10 largest (relative to home):")
        for path, size in git_repos[:10]:
            print(f"   - {str(path)!r:<30} {format_size(size)}")

        label = "Known lower bound (incomplete)" if issues else "Measured allocation"
        print(f"\n   {label} above threshold: {format_size(total_size)}")
        print("\n💡 If these are archived projects, preserve history:")
        print("   1. Verify every local commit/branch exists in a remote or bundle")
        print("   2. Archive the whole project instead of deleting only .git")
    elif issues:
        print("   Git history size unknown (incomplete scan)")
    else:
        print("   No large .git directories found in common project locations")

    return None if issues else total_size


def main():
    print("🔍 Development Environment Analysis")
    print("=" * 50)

    # Check each component
    docker = check_docker()
    brew_size = check_homebrew()
    npm_size = check_npm()
    pip_size = check_pip()
    git_size = check_old_git_repos()

    # Summary
    print("\n\n📊 Observed Allocations (Not a Savings Estimate)")
    print("=" * 50)
    if docker.image_bytes is not None:
        print(f"Docker engine images: {format_size(docker.image_bytes)} (host release unknown)")
    if brew_size:
        print(f"Homebrew cache:      {format_size(brew_size)}")
    if npm_size:
        print(f"npm cache:           {format_size(npm_size)}")
    if pip_size:
        print(f"pip cache:           {format_size(pip_size)}")
    if git_size:
        print(f"Git history:         {format_size(git_size)} (preserve until independently backed up)")

    print("Engine data, caches and Git history can overlap or have different owners.")
    print("Check volume ownership, rebuild costs and backups before planning any change.")
    print("Keep Git history. Each target requires separate review and approval.")

    if docker.incomplete:
        print("INCOMPLETE SCAN (Docker metadata)", file=sys.stderr)
    if any(size is None for size in (brew_size, npm_size, pip_size)):
        print("INCOMPLETE SCAN (package cache measurement)", file=sys.stderr)
        return 1
    return 1 if docker.incomplete or git_size is None else 0


if __name__ == '__main__':
    sys.exit(main())
