#!/usr/bin/env python3
"""
Find large files on macOS and categorize them.

Usage:
    uv run scripts/analyze_large_files.py --path PATH [--threshold SIZE] [--limit N]

Options:
    --threshold    Minimum file size in MB (default: 100)
    --path         Exact user-approved path to search (required)
    --limit        Maximum number of results (default: 50)
"""

import argparse
import os
import stat
import subprocess
import sys
from pathlib import Path


def format_size(bytes_size):
    """Convert bytes to human-readable format."""
    for unit in ['B', 'KB', 'MB', 'GB', 'TB']:
        if bytes_size < 1024.0:
            return f"{bytes_size:.1f} {unit}"
        bytes_size /= 1024.0
    return f"{bytes_size:.1f} PB"


def categorize_file(path):
    """
    Categorize file by type and suggest safety.

    Returns:
        (category, icon, safety_note)
    """
    suffix = path.suffix.lower()

    # Video files
    video_exts = {'.mp4', '.mov', '.avi', '.mkv', '.m4v', '.flv', '.wmv'}
    if suffix in video_exts:
        return ('Video', '🎬', 'Review and archive to external storage')

    # Archive files
    archive_exts = {'.zip', '.tar', '.gz', '.bz2', '.7z', '.rar', '.dmg'}
    if suffix in archive_exts:
        return ('Archive', '📦', 'Confirm contents and recovery value')

    # Disk images
    disk_exts = {'.iso', '.img', '.toast'}
    if suffix in disk_exts:
        return ('Disk Image', '💿', 'Confirm offline reinstall/recovery value')

    # Database files
    db_exts = {'.db', '.sqlite', '.sqlite3', '.sql'}
    if suffix in db_exts:
        return ('Database', '🗄️', '⚠️ Verify not in use before deleting')

    # Data files
    data_exts = {'.csv', '.json', '.xml', '.parquet', '.arrow'}
    if suffix in data_exts:
        return ('Data File', '📊', 'Archive or compress if historical data')

    # Log files: match by extension only. A substring check on the whole
    # name misclassifies catalog.pdf, dialog.wav, blog.zip, Prologue.mp4,
    # analog.avi, etc. as log files.
    log_exts = {'.log', '.log1', '.log2'}
    if suffix in log_exts or path.name.lower().endswith('.log.gz'):
        return ('Log File', '📝', 'Review diagnostic value and exact age')

    # Build artifacts
    build_patterns = ['.o', '.a', '.so', '.dylib', '.framework']
    if suffix in build_patterns:
        return ('Build Artifact', '🔨', 'Rebuildable; confirm project and rebuild cost')

    # Virtual machine images
    vm_exts = {'.vmdk', '.vdi', '.qcow2', '.vhd'}
    if suffix in vm_exts:
        return ('VM Image', '💻', '⚠️ Contains VM data, verify before deleting')

    # Other
    return ('Other', '📄', 'Review before deleting')


def display_name(text):
    """Keep whitespace and control characters unambiguous on one terminal line."""
    return text if text.isprintable() and text == text.strip() else repr(text)


def find_large_files(search_path, threshold_bytes, limit):
    """
    Find files larger than threshold using find command.

    Args:
        search_path: Path to search
        threshold_bytes: Minimum size in bytes
        limit: Maximum results, or None for the full count

    Returns:
        (files, issues) where files is a list of (path, size_bytes) tuples and
        issues lists every reason the scan is incomplete (empty means the scan
        completed and the result is authoritative).
    """
    # Exclude common directories to avoid
    exclude_dirs = [
        '.Trash',
        'Library/Caches',
        'Library/Application Support/MobileSync',  # iOS backups
        '.git',
        'node_modules',
        '__pycache__'
    ]

    # A relative name starting with a find expression must stay a path.
    root = os.fspath(search_path)
    if root.startswith(('-', '!', '(')):
        root = os.path.join('.', root)
    cmd = ['find', root, '-type', 'f', '-size', f'+{threshold_bytes}c']

    # Add exclusions
    for exclude in exclude_dirs:
        cmd.extend(['-not', '-path', f'*/{exclude}/*'])
    cmd.append('-print0')

    issues = []
    try:
        result = subprocess.run(cmd, capture_output=True, timeout=120, check=False)
    except subprocess.TimeoutExpired as expired:
        issues.append("find timed out; partial results below are incomplete")
        output = expired.stdout or b''
    except OSError as error:
        return [], [f'could not run find ({error.strerror}), scan incomplete']
    else:
        if result.returncode != 0:
            detail = os.fsdecode(result.stderr or b'').strip().splitlines()
            reason = display_name(detail[0]) if detail else f'exit status {result.returncode}'
            issues.append(f'find reported errors ({reason}); results are incomplete')
        output = result.stdout

    # A timeout can cut the last path mid-name. Never stat that prefix.
    records = output.split(b'\0')
    if records.pop() and not issues:
        issues.append('find returned an incomplete path')
    files = []
    for record in records:
        if not record:
            continue
        path = Path(os.fsdecode(record))
        try:
            info = path.lstat()
        except OSError:
            issues.append(f'could not measure file: {display_name(str(path))}')
            continue
        if not stat.S_ISREG(info.st_mode):
            issues.append(f'file type changed during scan: {display_name(str(path))}')
            continue
        files.append((path, info.st_size))

    files.sort(key=lambda item: (-item[1], item[0]))
    return (files if limit is None else files[:limit]), issues


def main():
    parser = argparse.ArgumentParser(
        description='Find large files on macOS'
    )
    parser.add_argument(
        '--threshold',
        type=int,
        default=100,
        help='Minimum file size in MB (default: 100)'
    )
    parser.add_argument(
        '--path',
        required=True,
        help='Exact user-approved path to search (required)'
    )
    parser.add_argument(
        '--limit',
        type=int,
        default=50,
        help='Maximum number of results (default: 50)'
    )
    args = parser.parse_args()
    if not args.path:
        parser.error('--path must not be empty')
    if args.limit < 1:
        parser.error('--limit must be at least 1')
    if args.threshold < 0:
        parser.error('--threshold cannot be negative')

    threshold_bytes = args.threshold * 1024 * 1024
    search_path = os.path.expanduser(args.path)

    print(f"🔍 Searching for files larger than {args.threshold} MB")
    print(f"📂 Search path: {display_name(search_path)}")
    print("=" * 80)
    print("This may take a few minutes...\n")

    large_files, scan_issues = find_large_files(search_path, threshold_bytes, None)

    if scan_issues:
        print("\n⚠️  INCOMPLETE SCAN — results may be missing entries:")
        for issue in scan_issues:
            print(f"   - {issue}")

    if not large_files:
        if scan_issues:
            print(
                "❌ The scan did not complete, so entries may be missing; "
                "this is not a clean result.",
                file=sys.stderr
            )
            print(
                "   Resolve the cause (permissions, timeout) or narrow --path, then rerun.",
                file=sys.stderr
            )
            return 1
        print("✅ No large files found above the threshold.")
        return 0

    print(f"\n📦 Found {len(large_files)} large files")
    if len(large_files) > args.limit:
        print(f"Showing {args.limit} of {len(large_files)} matches. Totals cover the displayed rows only.")
        large_files = large_files[:args.limit]
    print("Sizes are logical file lengths. Physical space released may differ.")
    print("=" * 80)
    print(f"{'#':<4} {'Size':<12} {'Type':<12} {'Location'}")
    print("-" * 80)

    # Group by category
    by_category = {}
    total_size = 0

    for i, (path, size) in enumerate(large_files, 1):
        category, icon, note = categorize_file(path)

        # Shorten path for display
        try:
            rel_path = path.relative_to(Path.home())
            display_path = f"~/{rel_path}"
        except ValueError:
            display_path = str(path)

        print(f"{i:<4} {format_size(size):<12} {icon} {category:<10} {display_name(display_path)}")

        # Track by category
        if category not in by_category:
            by_category[category] = {'count': 0, 'size': 0, 'note': note}
        by_category[category]['count'] += 1
        by_category[category]['size'] += size
        total_size += size

    print("-" * 80)
    print(f"{'Total':<4} {format_size(total_size):<12}")

    # Category summary
    print("\n\n📊 Breakdown by Category")
    print("=" * 80)
    for category, data in sorted(
        by_category.items(),
        key=lambda x: x[1]['size'],
        reverse=True
    ):
        print(f"\n{category}")
        print(f"  Files: {data['count']}")
        print(f"  Total: {format_size(data['size'])}")
        print(f"  💡 {data['note']}")

    print("\n\n💡 Next Steps:")
    print("   1. Review the list and identify files you no longer need")
    print("   2. For videos/archives: consider moving to external storage")
    print("   3. For databases/VMs: verify they're not in use")
    print("   4. Return exact candidates to the main skill's impact and confirmation gate")

    if scan_issues:
        print("\n⚠️  Exit 1: the scan was incomplete (see warnings above); "
              "the listed findings are valid but not exhaustive.", file=sys.stderr)
        return 1

    return 0


if __name__ == '__main__':
    sys.exit(main())
