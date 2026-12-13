#!/usr/bin/env python3
"""
Analyze development environment and find cleanable resources.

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
import stat
import subprocess
import sys
from pathlib import Path


def format_size(bytes_size):
    """Convert bytes to human-readable format."""
    if bytes_size is None:
        return "Unknown"
    for unit in ['B', 'KB', 'MB', 'GB', 'TB']:
        if bytes_size < 1024.0:
            return f"{bytes_size:.1f} {unit}"
        bytes_size /= 1024.0
    return f"{bytes_size:.1f} PB"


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
            return result.stdout.strip()
        return None
    except (subprocess.TimeoutExpired, FileNotFoundError):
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


def check_docker():
    """Check Docker resources."""
    print("\n🐳 Docker Resources")
    print("=" * 50)

    # Check if Docker is installed
    if not run_command(['which', 'docker']):
        print("   Docker not installed or not in PATH")
        return 0

    # Check if Docker daemon is running
    if not run_command(['docker', 'info']):
        print("   Docker daemon not running")
        return 0

    total_size = 0

    # Images
    images_output = run_command(['docker', 'images', '-q'])
    if images_output:
        image_count = len(images_output.split('\n'))
        print(f"\n📦 Images: {image_count}")

        # Get size estimate
        system_output = run_command(['docker', 'system', 'df', '--format', '{{json .}}'])
        if system_output:
            for line in system_output.split('\n'):
                try:
                    data = json.loads(line)
                    if data.get('Type') == 'Images':
                        size_str = data.get('Size', '')
                        # Parse size (format like "1.2GB")
                        if 'GB' in size_str:
                            size = float(size_str.replace('GB', '')) * 1024 * 1024 * 1024
                        elif 'MB' in size_str:
                            size = float(size_str.replace('MB', '')) * 1024 * 1024
                        else:
                            size = 0
                        print(f"   Engine-reported image allocation: {format_size(size)}")
                        print("   Host physical release is unknown until exact-object analysis")
                        total_size += size
                except (json.JSONDecodeError, ValueError):
                    pass

    # Containers
    containers_output = run_command(['docker', 'ps', '-a', '-q'])
    if containers_output:
        container_count = len(containers_output.split('\n'))
        stopped = run_command(['docker', 'ps', '-a', '-f', 'status=exited', '-q'])
        stopped_count = len(stopped.split('\n')) if stopped else 0
        print(f"\n📦 Containers: {container_count} total, {stopped_count} stopped")

    # Volumes
    volumes_output = run_command(['docker', 'volume', 'ls', '-q'])
    if volumes_output:
        volume_count = len(volumes_output.split('\n'))
        print(f"\n📦 Volumes: {volume_count}")

        # List volumes
        for volume in volumes_output.split('\n')[:5]:  # Show first 5
            inspect = run_command(['docker', 'volume', 'inspect', volume])
            print(f"   - {volume}")
        if volume_count > 5:
            print(f"   ... and {volume_count - 5} more")

    # Build cache
    buildx_output = run_command(['docker', 'buildx', 'du'])
    if buildx_output and 'Total:' in buildx_output:
        print(f"\n📦 Build Cache:")
        for line in buildx_output.split('\n'):
            if 'Total:' in line:
                print(f"   {line}")

    print("\n💡 Cleanup: Remove specific images/volumes by ID/name (see SKILL.md)")
    print("   ⚠️  NEVER use 'docker system prune' -- always specify exact objects")

    return total_size


def check_homebrew():
    """Check Homebrew cache."""
    print("\n🍺 Homebrew")
    print("=" * 50)

    if not run_command(['which', 'brew']):
        print("   Homebrew not installed")
        return 0

    cache_path = run_command(['brew', '--cache'])
    if cache_path and os.path.exists(cache_path):
        size = get_dir_size(cache_path)
        print(f"   Cache location: {cache_path}")
        print(f"   Cache size: {format_size(size)}")
        print(f"\n💡 Cleanup command: brew cleanup -s")
        return size

    return 0


def check_npm():
    """Check npm cache."""
    print("\n📦 npm")
    print("=" * 50)

    if not run_command(['which', 'npm']):
        print("   npm not installed")
        return 0

    cache_path = run_command(['npm', 'config', 'get', 'cache'])
    if cache_path and cache_path != 'undefined' and os.path.exists(cache_path):
        size = get_dir_size(cache_path)
        print(f"   Cache location: {cache_path}")
        print(f"   Cache size: {format_size(size)}")
        print(f"\n💡 Cleanup command: npm cache clean --force")
        return size

    return 0


def check_pip():
    """Check pip cache."""
    print("\n🐍 pip")
    print("=" * 50)

    # Try pip3 first
    pip_cmd = 'pip3' if run_command(['which', 'pip3']) else 'pip'

    if not run_command(['which', pip_cmd]):
        print("   pip not installed")
        return 0

    cache_dir = run_command([pip_cmd, 'cache', 'dir'])
    if cache_dir and os.path.exists(cache_dir):
        size = get_dir_size(cache_dir)
        print(f"   Cache location: {cache_dir}")
        print(f"   Cache size: {format_size(size)}")
        print(f"\n💡 Cleanup command: {pip_cmd} cache purge")
        return size

    return 0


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
    docker_size = check_docker()
    brew_size = check_homebrew()
    npm_size = check_npm()
    pip_size = check_pip()
    git_size = check_old_git_repos()

    # Summary
    print("\n\n📊 Observed Allocations (Not a Savings Estimate)")
    print("=" * 50)
    if docker_size:
        print(f"Docker engine images: {format_size(docker_size)} (host release unknown)")
    if brew_size:
        print(f"Homebrew cache:      {format_size(brew_size)}")
    if npm_size:
        print(f"npm cache:           {format_size(npm_size)}")
    if pip_size:
        print(f"pip cache:           {format_size(pip_size)}")
    if git_size:
        print(f"Git history:         {format_size(git_size)} (preserve until independently backed up)")

    print("No combined savings total is computed: these categories have different")
    print("ownership, rebuild cost, sharing, and host-physical-release semantics.")

    print("\n💡 Next Steps:")
    print("   1. Review Docker volumes before cleanup (may contain data)")
    print("   2. Package manager caches are rebuildable; confirm redownload cost")
    print("   3. Preserve .git history; archive the whole obsolete project")

    if any(size is None for size in (brew_size, npm_size, pip_size)):
        print("INCOMPLETE SCAN (package cache measurement)", file=sys.stderr)
        return 1
    return 1 if git_size is None else 0


if __name__ == '__main__':
    sys.exit(main())
