#!/usr/bin/env python3
"""
Analyze macOS cache directories and categorize them by size and safety.

Usage:
    python3 analyze_caches.py [--user-only] [--min-size SIZE] [--include-dev]

Options:
    --user-only    Only scan user caches (~/Library/Caches), skip system caches
    --min-size     Non-negative minimum size in MiB to report (default: 10)
    --include-dev  Also check confirmed developer caches outside the user
                   cache and log directories. Review unresolved locations.
"""

import os
import re
import sys
import subprocess
import argparse
import stat
from pathlib import Path


def display_path(path):
    """Keep paths with control characters or undecodable bytes on one line."""
    text = os.fsdecode(path)
    return text if text.isprintable() else repr(text)


def report_unknown(path, reason):
    """Keep failed observations distinct from successful zero measurements."""
    print(f"⚠️  unknown: {display_path(path)}: {reason}", file=sys.stderr)


def get_dir_size(path):
    """
    Get directory size using du command.

    Args:
        path: Directory path

    Returns:
        Size in bytes (including a measured zero), or None if unknown.
        Failure diagnostics are written to stderr with the exact path.
    """
    try:
        result = subprocess.run(['du', '-sk', path], capture_output=True, timeout=30)
        if result.returncode != 0:
            report_unknown(path, f"du exited {result.returncode}; "
                           f"stderr={result.stderr.strip()!r}; "
                           f"partial stdout={result.stdout.strip()!r}")
            return None
        # BSD du echoes the path after a tab. Match the full byte string,
        # including newlines inside a filename, before accepting the reading.
        quantity, tab, echoed = os.fsencode(result.stdout).partition(b'\t')
        requested = os.fsencode(path)
        if (not tab or not quantity.isdigit() or len(quantity) > 20
                or echoed not in (requested, requested + b'\n')):
            report_unknown(path, f"invalid du output {result.stdout!r}")
            return None
        return int(quantity) * 1024
    except subprocess.TimeoutExpired as exc:
        report_unknown(path, f"du timed out after {exc.timeout}s; "
                       f"stderr={exc.stderr!r}; partial stdout={exc.output!r}")
    except ValueError as exc:
        report_unknown(path, f"invalid du output or path: {exc}")
    except OSError as exc:
        report_unknown(path, f"could not run du: {exc}")
    return None


def format_size(bytes_size):
    """Convert bytes to human-readable format."""
    if bytes_size is None:
        return 'unknown'
    for unit in ['B', 'KiB', 'MiB', 'GiB', 'TiB']:
        if bytes_size < 1024.0:
            return f"{bytes_size:.1f} {unit}"
        bytes_size /= 1024.0
    return f"{bytes_size:.1f} PiB"


def analyze_cache_dir(base_path, min_size_bytes):
    """
    Analyze a cache directory and list subdirectories by size.

    Args:
        base_path: Path to cache directory
        min_size_bytes: Minimum size to report

    Returns:
        List of (name, path, size_bytes) tuples; None sizes are unknown and
        always retained, even above the reporting threshold.
    """
    results = []
    if os.path.islink(base_path):
        report_unknown(base_path, 'scan root is a symbolic link')
        return [(os.path.basename(base_path), base_path, None)]
    try:
        entries = os.scandir(base_path)
    except FileNotFoundError:
        return []
    except OSError as exc:
        report_unknown(base_path, f"could not scan directory: {exc}")
        return [(os.path.basename(base_path), base_path, None)]
    try:
        with entries:
            for entry in entries:
                try:
                    if entry.is_dir(follow_symlinks=False):
                        size = get_dir_size(entry.path)
                        if size is None or size >= min_size_bytes:
                            results.append((entry.name, entry.path, size))
                    elif entry.is_symlink():
                        report_unknown(entry.path, 'symbolic link skipped')
                        results.append((entry.name, entry.path, None))
                except OSError as exc:
                    report_unknown(entry.path, f"could not inspect entry: {exc}")
                    results.append((entry.name, entry.path, None))
    except OSError as exc:
        report_unknown(base_path, f"could not scan directory: {exc}")
        results.append((os.path.basename(base_path), base_path, None))

    # Known values descend; failed observations remain visible after them.
    results.sort(key=lambda x: (x[2] is not None, x[2] or 0), reverse=True)
    return results


def categorize_safety(name):
    """
    Categorize cache safety based on name patterns.

    Returns:
        ('rebuildable'|'check'|'keep', reason)
    """
    name_lower = name.lower()

    # Preserve-by-default developer caches (references/cleanup_targets.md's
    # high-value table): technically rebuildable, but the rebuild/redownload cost
    # is high (model weights, browser binaries, package content addressed for
    # constrained networks). These stay OUT of any action set until the user
    # accepts the restoration cost — so they must never carry the 'rebuildable'
    # label the generic patterns below would give them.
    preserve_patterns = [
        'uv', 'npm', 'huggingface', 'modelscope',  # tool/package/model caches
        'playwright', 'puppeteer',                 # browser binaries for automation
    ]
    if any(pattern in name_lower for pattern in preserve_patterns):
        return ('keep', 'Preserve-by-default (cleanup_targets.md) — high rebuild cost')

    # Rebuildable caches; still require an impact decision before deletion
    safe_patterns = [
        'chrome', 'firefox', 'safari', 'edge',  # Browsers
        'spotify', 'slack', 'discord',           # Communication
        'pip', 'npm', 'homebrew',                # Package managers
        'temp', 'tmp', 'cache'                   # Generic temp
    ]
    if any(pattern in name_lower for pattern in safe_patterns):
        return ('rebuildable', 'Rebuildable; confirm redownload/rebuild cost')

    # Check before deleting
    check_patterns = [
        'xcode', 'android',     # IDEs (may slow next launch)
        'jetbrains', 'vscode',
        'docker'                # May contain important build cache
    ]
    if any(pattern in name_lower for pattern in check_patterns):
        return ('check', 'May slow down next application launch')

    # Default: check first
    return ('check', 'Unknown application, verify before deleting')


def resolve_dev_cache_paths():
    """
    Resolve developer-cache paths from each tool's OWN configuration, per
    cleanup_targets.md's "the tool/application configuration is the path
    authority" rule — never from hardcoded guesses.

    Returns:
        List of (label, path_or_None, unresolved_reason_or_None). A None path with
        a reason means the tool config could not be resolved here (e.g. the tool
        binary is absent) — surfaced explicitly, never silently dropped, so the
        reader can tell "path not found" from "below threshold".
    """
    home = os.path.expanduser('~')

    def tool_cli(*argv):
        """Run a tool's path-resolving subcommand; return plain stdout or None.

        Strips ANSI escape sequences: some tools colorize their output when the
        environment forces color (FORCE_COLOR / CLICOLOR_FORCE, common under
        launchd/cron or other shells), and `.strip()` does not remove escape
        codes — a colored path then fails every os.path check that follows
        (verified 2026-09-19: `uv cache dir` under FORCE_COLOR=1 returns
        '\\x1b[36m~/.cache/uv\\x1b[39m', making isdir() False and
        silently dropping the largest dev cache from the report).
        """
        try:
            r = subprocess.run(list(argv), capture_output=True, text=True, timeout=15)
            plain = re.sub(r'\x1b\[[0-9;]*m', '', r.stdout)
            plain = plain.removesuffix('\n')
            if (r.returncode == 0 and plain and plain == plain.strip()
                    and len(plain.splitlines()) == 1 and '\x00' not in plain):
                return plain
        except (OSError, UnicodeError, subprocess.TimeoutExpired):
            pass
        return None

    xdg_cache = os.environ.get('XDG_CACHE_HOME') or os.path.join(home, '.cache')

    specs = []

    # uv: `uv cache dir` honors --cache-dir / UV_CACHE_DIR / uv config (the authority).
    uv_path = tool_cli('uv', 'cache', 'dir')
    if uv_path is None:
        uv_path = os.environ.get('UV_CACHE_DIR') or os.path.join(xdg_cache, 'uv')
        specs.append(('.cache/uv', uv_path,
                      'resolved from UV_CACHE_DIR/XDG default — `uv` did not confirm this path'))
    else:
        specs.append(('.cache/uv (uv cache dir)', uv_path, None))

    # npm: `npm config get cache` is the authority; fall back to ~/.npm.
    npm_path = tool_cli('npm', 'config', 'get', 'cache')
    if npm_path is None:
        npm_path = os.path.join(home, '.npm')
        specs.append(('.npm', npm_path,
                      'resolved from ~/.npm default — `npm` did not confirm this path'))
    else:
        specs.append(('.npm (npm config get cache)', npm_path, None))

    # Hugging Face: HF_HOME / HF_HUB_CACHE per its env-var contract; fall back default.
    hf = os.environ.get('HF_HUB_CACHE') or (
        os.path.join(os.environ['HF_HOME'], 'hub') if os.environ.get('HF_HOME') else None
    ) or os.path.join(xdg_cache, 'huggingface')
    specs.append(('.cache/huggingface', hf, None))

    # Playwright: PLAYWRIGHT_BROWSERS_PATH is the authority when set; the default
    # lives UNDER ~/Library/Caches (already covered by the user-cache scan), so it is
    # only added here when the env var points elsewhere (avoids the double-count).
    pw = os.environ.get('PLAYWRIGHT_BROWSERS_PATH')
    if pw:
        specs.append(('playwright (PLAYWRIGHT_BROWSERS_PATH)', pw, None))

    # Remaining fixed-layout tool caches (no env-var authority; default location only).
    for label, rel in [
        ('.cache/modelscope', os.path.join(xdg_cache, 'modelscope')),
        ('.cache/go-build', os.path.join(xdg_cache, 'go-build')),
        ('.cache/puppeteer', os.path.join(xdg_cache, 'puppeteer')),
        ('.cache/pypoetry', os.path.join(xdg_cache, 'pypoetry')),
        ('.bun/install/cache', os.path.join(home, '.bun/install/cache')),
        ('.cargo/registry', os.path.join(home, '.cargo/registry')),
    ]:
        specs.append((label, rel, None))

    return specs


def analyze_xdg_dev_caches(min_size_bytes, *, covered=None):
    """Return measured rows and unresolved locations, without overlapping roots.

    Scan parents first. A failed or unconfirmed parent cannot stand in for
    a known child. The optional covered list records omitted measurements.
    """
    user_roots = [os.path.realpath(os.path.expanduser(p))
                  for p in ('~/Library/Caches', '~/Library/Logs')]
    results = []
    unresolved = []
    candidates = []

    for label, path, reason in resolve_dev_cache_paths():
        if reason or not path:
            unresolved.append((label, path, reason or 'no configured path'))
            continue
        path = os.fsdecode(path)
        if not os.path.isabs(path) or '\x00' in path or '\n' in path or '\r' in path:
            unresolved.append((label, path, 'expected one absolute directory path'))
            continue
        path = path.rstrip(os.sep) or os.sep
        canon = os.path.realpath(path)
        # Do not expand a cache probe to a whole home, a parent of the
        # approved scopes or a system cache supplied as a user tool path.
        if (any(os.path.commonpath([root, canon]) == canon and canon != root
                for root in user_roots)
                or os.path.commonpath(['/Library/Caches', canon]) in (canon, '/Library/Caches')):
            unresolved.append((label, path, 'overlaps a broader or system scope'))
            continue
        candidates.append((canon, label, path))

    measured = user_roots.copy()
    seen = set()
    directories = {}
    for canon, label, path in sorted(candidates, key=lambda row: len(Path(row[0]).parts)):
        parent = next((root for root in measured
                       if os.path.commonpath([root, canon]) == root), None)
        if parent is not None:
            if covered is not None:
                covered.append((label, path, parent))
            continue
        if canon in seen:
            continue
        try:
            info = os.stat(path, follow_symlinks=False)
        except FileNotFoundError:
            unresolved.append((label, path, 'configured path does not exist'))
            continue
        except OSError as exc:
            report_unknown(path, f"could not inspect developer cache: {exc}")
            results.append((label, path, None))
            continue
        if not stat.S_ISDIR(info.st_mode):
            unresolved.append((label, path, 'expected a directory, not a file or link'))
            continue
        # Distinct spellings can name the same directory on case-insensitive volumes.
        identity = (info.st_dev, info.st_ino)
        if identity in directories:
            if covered is not None:
                covered.append((label, path, directories[identity]))
            continue
        seen.add(canon)
        directories[identity] = canon
        size = get_dir_size(path)
        if size is not None:
            measured.append(canon)
        if size is None or size >= min_size_bytes:
            results.append((label, path, size))
    results.sort(key=lambda x: (x[2] is not None, x[2] or 0), reverse=True)
    return results, unresolved


def cache_decision(name, path, size, protected):
    """A broad row must not downgrade a protected nested tool cache."""
    if size is None:
        return '🔴 keep'
    if protected:
        canon = os.path.realpath(path)
        if any(os.path.commonpath([canon, child]) == canon for child in protected):
            return '🔴 keep'
    decision, _ = categorize_safety(name)
    return ('🔴 ' if decision == 'keep' else '🟡 ') + decision


def main():
    parser = argparse.ArgumentParser(
        description='Analyze macOS cache directories'
    )
    parser.add_argument(
        '--user-only',
        action='store_true',
        help='Only scan user caches (skip system caches)'
    )
    parser.add_argument(
        '--include-dev',
        action='store_true',
        help='Also scan XDG/tool-owned developer caches '
             '(~/.cache/uv, ~/.npm, ...) — outside ~/Library/Caches'
    )
    parser.add_argument(
        '--min-size',
        type=int,
        default=10,
        help='Non-negative minimum size in MiB to report (default: 10)'
    )
    args = parser.parse_args()

    if args.min_size < 0:
        parser.error('--min-size must be non-negative')
    min_size_bytes = args.min_size * 1024 * 1024

    print("🔍 Analyzing macOS Cache Directories")
    print("=" * 50)

    # User caches
    user_cache_path = os.path.expanduser('~/Library/Caches')
    print(f"\n📂 User Caches: {display_path(user_cache_path)}")
    print("-" * 50)

    user_caches = analyze_cache_dir(user_cache_path, min_size_bytes)
    protected = set()
    if args.include_dev:
        covered = []
        dev_caches, dev_unresolved = analyze_xdg_dev_caches(min_size_bytes, covered=covered)
        for label, path, parent in covered:
            if categorize_safety(label)[0] == 'keep':
                protected.update((parent, os.path.realpath(path)))
    total_user = 0
    incomplete_user = any(size is None for _, _, size in user_caches)
    incomplete = incomplete_user

    if user_caches:
        print(f"{'Application':<40} {'Size':<12} {'Decision'}")
        print("-" * 70)
        for name, path, size in user_caches:
            decision = cache_decision(name, path, size, protected)
            print(f"{display_path(name):<40} {format_size(size):<12} {decision}")
            if size is None:
                print(f"   unknown allocation: {display_path(path)} (see stderr diagnostics)")
            else:
                total_user += size
        print("-" * 70)
        label = 'Known lower bound (incomplete)' if incomplete_user else 'Total'
        print(f"{label:<40} {format_size(total_user):<12}")
    else:
        print("No cache directories found above minimum size.")

    # User logs
    user_log_path = os.path.expanduser('~/Library/Logs')
    try:
        log_info = os.stat(user_log_path, follow_symlinks=False)
    except FileNotFoundError:
        log_exists = False
    except OSError as exc:
        report_unknown(user_log_path, f"could not inspect logs: {exc}")
        log_exists = True
        log_size = None
    else:
        log_exists = True
        if stat.S_ISDIR(log_info.st_mode):
            log_size = get_dir_size(user_log_path)
        else:
            report_unknown(user_log_path, 'expected a directory, not a file or link')
            log_size = None
    if log_exists:
        if log_size is None or log_size >= min_size_bytes:
            print(f"\n📝 User Logs: {display_path(user_log_path)}")
            print(
                f"   Size: {format_size(log_size)} "
                "🟡 Diagnostic history — review exact targets"
            )
            if log_size is None:
                incomplete_user = incomplete = True
                print("   unknown allocation (see stderr diagnostics)")
            else:
                total_user += log_size

    # Developer caches outside ~/Library/Caches. Pass --include-dev to scan them:
    # --user-only controls the SYSTEM cache section only; it does not affect this.
    if args.include_dev:
        print("\n\n⚙️  Developer caches (XDG / tool-owned, outside ~/Library/Caches):")
        print("-" * 50)
        total_dev = 0
        incomplete_dev = (any(size is None for _, _, size in dev_caches)
                          or bool(dev_unresolved))
        incomplete = incomplete or incomplete_dev

        if dev_caches:
            print(f"{'Cache':<44} {'Size':<12} {'Decision'}")
            print("-" * 84)
            for name, path, size in dev_caches:
                decision = cache_decision(name, path, size, protected)
                print(f"{name:<44} {format_size(size):<12} {decision}")
                if size is None:
                    print(f"   unknown allocation: {display_path(path)} (see stderr diagnostics)")
                else:
                    total_dev += size
            print("-" * 84)
            label = ('Known lower bound (incomplete)' if incomplete_dev
                     else 'Developer subtotal above threshold')
            print(f"{label:<44} {format_size(total_dev):<12}")
            print(
                "\n   Paths resolved from each tool's own config (uv cache dir, "
                "npm config get cache, HF_HOME/HF_HUB_CACHE, PLAYWRIGHT_BROWSERS_PATH)."
            )
            print(
                "   🔴 keep = preserve-by-default per references/cleanup_targets.md "
                "(rebuildable does NOT mean proposable)."
            )
        elif dev_unresolved:
            print("No measured developer caches above minimum size; paths unresolved.")
        else:
            print("No developer caches above minimum size found.")

        if covered:
            print("\n   Overlapping paths excluded from the developer subtotal:")
            print("   Preserve nested caches until their ownership and rebuild cost are known.")
            for label, path, parent in covered:
                print(f"      {label} -> {display_path(path)} (under {display_path(parent)})")
        if dev_unresolved:
            print("\n   ⚠️  Paths needing attention (not counted in the total above):")
            for label, path, reason in dev_unresolved:
                location = display_path(path) if path else '(unresolved)'
                print(f"      {label} -> {location}")
                print(f"        ({reason})")

    # System caches (if not --user-only)
    if not args.user_only:
        print("\n\n📂 System Caches: /Library/Caches")
        print("-" * 50)
        print("⚠️  Requires administrator privileges to delete")

        system_cache_path = '/Library/Caches'
        system_caches = analyze_cache_dir(system_cache_path, min_size_bytes)
        total_system = 0
        measured_system = 0
        incomplete_system = any(size is None for _, _, size in system_caches)
        incomplete = incomplete or incomplete_system

        if system_caches:
            print(f"{'Application':<40} {'Size':<12}")
            print("-" * 70)
            known_system = [row for row in system_caches if row[2] is not None]
            unknown_system = [row for row in system_caches if row[2] is None]
            measured_system = sum(size for _, _, size in known_system)
            for name, path, size in known_system[:10] + unknown_system:
                print(f"{display_path(name):<40} {format_size(size):<12}")
                if size is None:
                    print(f"   unknown allocation: {display_path(path)} (see stderr diagnostics)")
                else:
                    total_system += size
            if len(known_system) > 10:
                print(f"... and {len(known_system) - 10} more measured entries")
            print("-" * 70)
            label = 'Known displayed (incomplete)' if incomplete_system else 'Displayed (up to 10)'
            print(f"{label:<40} {format_size(total_system):<12}")
        else:
            print("No cache directories found above minimum size.")

    # Summary
    print("\n" + "=" * 50)
    print("📊 Summary")
    print("=" * 50)
    user_label = ('Known user cache/log lower bound above threshold (incomplete)'
                  if incomplete_user else 'Observed user cache/log allocation above threshold')
    print(f"{user_label}: {format_size(total_user)}")
    if args.include_dev:
        dev_label = ('Known developer-cache lower bound above threshold (incomplete)'
                     if incomplete_dev else 'Observed developer-cache allocation above threshold')
        print(f"{dev_label}: {format_size(total_dev)}")
    if not args.user_only:
        system_label = ('Known displayed system-cache lower bound (incomplete)'
                        if incomplete_system else 'Displayed system-cache allocation (up to 10)')
        print(f"{system_label}: {format_size(total_system)}")
        all_system = ('Known system-cache lower bound above threshold (incomplete)'
                      if incomplete_system else 'Observed system-cache allocation above threshold')
        print(f"{all_system}: {format_size(measured_system)}")

    if incomplete:
        print("Scan incomplete: unknown allocations or unresolved developer paths; "
              "known subtotals exclude them and are lower bounds, not complete totals.")

    print("These are inventory allocations, not approved or guaranteed physical savings.")
    if not args.include_dev:
        print(
            "Developer caches outside the listed scopes were not checked. "
            "Use --include-dev only for approved developer cache paths."
        )

    print("\n💡 Next Steps:")
    print("   1. Review the list above")
    print("   2. Review rebuild/redownload cost for each exact cache target")
    print("   3. For 🟡 items, verify the application is not running")
    print("   4. Return exact candidates to the main skill's impact and confirmation gate")

    return 1 if incomplete else 0


if __name__ == '__main__':
    sys.exit(main())
