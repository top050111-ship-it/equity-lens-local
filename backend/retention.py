# Copyright (C) 2026 Seungbeom Hong
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Disk retention for local caches, reports and diagnostic logs.

Everything the local app accumulates under the data directory used to
grow without bound: report JSON/Markdown pairs, per-run model-call
diagnostic logs, the price-history cache and the public-source cache.
This module prunes only those known patterns, newest first, under
count and age caps. It never touches holdings caches, the comparison
baseline (``research_previous.json``), ``latest_*`` pointers or any
file outside the four managed subdirectories, and it skips symlinks.

Defaults (each overridable by environment, ``0`` disables that cap):

- reports: newest 50 pairs, at most 180 days old
  (``EQUITY_RETENTION_REPORTS``, ``EQUITY_RETENTION_REPORT_DAYS``)
- diagnostics ``*.jsonl`` (including nested subdirectories at any
  depth): newest 30 files, at most 90 days old, each file at most
  10 MiB — a single append-only log (the worker's) is trimmed to its
  newest lines instead of growing without bound. A single record
  larger than the cap cannot be kept whole without breaking the cap,
  so trimming drops it and leaves one ``retention_truncated`` marker
  line instead of a partial, unparseable record — unless the cap is
  smaller than the marker itself, in which case the file is emptied
  rather than exceeding the cap
  (``EQUITY_RETENTION_DIAGNOSTICS``, ``EQUITY_RETENTION_DIAGNOSTIC_DAYS``,
  ``EQUITY_RETENTION_DIAGNOSTIC_MAX_BYTES``; ``0`` disables the size cap)
- price-history / public caches ``*.json``: at most 30 days old and
  newest 500 files (``EQUITY_RETENTION_CACHE_DAYS``,
  ``EQUITY_RETENTION_CACHE_FILES``)

Report JSON embeds unverified diagnostics (``diagnostic_draft``
entries and ``diagnostics.model_calls``). The saved file keeps them —
the repair tools need them — but ``strip_diagnostics`` produces the
shareable copy, and the CLI below exports that by default::

    python retention.py prune [--data-dir DIR] [--dry-run]
    python retention.py export-report REPORT.json OUT.json
        [--include-diagnostics]
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import tempfile
import time
from pathlib import Path

from common import write_private

_DAY = 86_400


def _cap(name, default):
    raw = os.getenv(name)
    if raw is None or raw == '':
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value >= 0 else default


def retention_settings():
    return {
        'reports': _cap('EQUITY_RETENTION_REPORTS', 50),
        'report_days': _cap('EQUITY_RETENTION_REPORT_DAYS', 180),
        'diagnostics': _cap('EQUITY_RETENTION_DIAGNOSTICS', 30),
        'diagnostic_days': _cap('EQUITY_RETENTION_DIAGNOSTIC_DAYS', 90),
        'diagnostic_max_bytes': _cap(
            'EQUITY_RETENTION_DIAGNOSTIC_MAX_BYTES', 10 * 1024 * 1024),
        'cache_days': _cap('EQUITY_RETENTION_CACHE_DAYS', 30),
        'cache_files': _cap('EQUITY_RETENTION_CACHE_FILES', 500),
    }


def _managed_files(directory, suffixes):
    """Regular files directly inside ``directory`` (no symlinks)."""
    directory = Path(directory)
    if not directory.is_dir() or directory.is_symlink():
        return []
    found = []
    for path in directory.iterdir():
        if path.suffix not in suffixes or path.is_symlink() or not path.is_file():
            continue
        try:
            found.append((path.stat().st_mtime, path))
        except OSError:
            continue
    return sorted(found, reverse=True)  # newest first


def _managed_files_recursive(directory, suffixes):
    """Like ``_managed_files`` but descending into subdirectories.

    Diagnostic logs can land in nested directories (per-run or
    per-worker folders); a top-level-only scan left those unbounded,
    and a fixed depth cap left anything deeper unbounded too. There
    is no depth limit: symlinked directories are never followed and
    symlinked files are skipped, as at the top level, and each real
    directory (device + inode) is visited once, so bind mounts or
    hard-linked trees cannot loop the scan.
    """
    directory = Path(directory)
    if not directory.is_dir() or directory.is_symlink():
        return []
    found = []
    seen = set()
    stack = [directory]
    while stack:
        current = stack.pop()
        try:
            stat = current.stat()
        except OSError:
            continue
        identity = (stat.st_dev, stat.st_ino)
        if identity in seen:
            continue
        seen.add(identity)
        try:
            entries = list(current.iterdir())
        except OSError:
            continue
        for path in entries:
            if path.is_symlink():
                continue
            if path.is_dir():
                stack.append(path)
            elif path.suffix in suffixes and path.is_file():
                try:
                    found.append((path.stat().st_mtime, path))
                except OSError:
                    continue
    return sorted(found, reverse=True)  # newest first


def trim_jsonl(path, max_bytes, *, keep_bytes=None):
    """Trim an append-only ``.jsonl`` to its newest complete lines.

    Returns True when the file was rewritten. The replacement is
    atomic (temp file + rename, mode 0600) and keeps whole lines
    only, so the result stays parseable line by line. ``keep_bytes``
    below ``max_bytes`` amortizes repeated trims at append time.
    """
    path = Path(path)
    if not max_bytes or max_bytes <= 0 or path.is_symlink():
        return False
    try:
        size = path.stat().st_size
    except OSError:
        return False
    if size <= max_bytes:
        return False
    keep = max_bytes if keep_bytes is None else max(0, min(keep_bytes, max_bytes))
    try:
        with path.open('rb') as stream:
            stream.seek(size - keep)
            tail = stream.read()
    except OSError:
        return False
    # Drop the first (partial) line; what remains is whole records.
    # When no complete record fits in the kept tail — one record
    # larger than the cap — keeping it whole would break the cap and
    # keeping its tail would leave an unparseable partial record, so
    # the oversized record is dropped and a marker line records why
    # the log restarts here.
    newline = tail.find(b'\n')
    tail = tail[newline + 1:] if newline >= 0 else b''
    if not tail.strip():
        marker = (json.dumps({'retention_truncated': True,
                               'reason': 'single record exceeded '
                                         'diagnostic size cap'})
                  .encode() + b'\n')
        # A cap smaller than the marker must still be honoured: an
        # empty (parseable) log beats a marker that breaks the cap.
        tail = marker if len(marker) <= max_bytes else b''
    fd, name = tempfile.mkstemp(prefix='.' + path.name + '.', suffix='.tmp',
                                 dir=path.parent)
    temp = Path(name)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(tail)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temp, 0o600)
        os.replace(temp, path)
    except OSError:
        temp.unlink(missing_ok=True)
        return False
    return True


def _prune(files, *, keep, max_age_days, now_epoch, dry_run):
    """Delete files beyond the count cap or older than the age cap.

    The single newest file is always kept, whatever the caps say, so
    pruning can never delete the only copy of the latest result.
    """
    removed = []
    for index, (mtime, path) in enumerate(files):
        too_many = keep and index >= keep
        too_old = max_age_days and now_epoch - mtime > max_age_days * _DAY
        if index == 0 or not (too_many or too_old):
            continue
        removed.append(path)
        if not dry_run:
            try:
                path.unlink()
            except OSError:
                removed.pop()
    return removed


def prune_data_dir(data_dir, *, settings=None, now_epoch=None, dry_run=False):
    """Apply every retention cap under ``data_dir``; return removals."""
    data_dir = Path(data_dir)
    settings = retention_settings() if settings is None else settings
    now_epoch = time.time() if now_epoch is None else now_epoch
    removed = {}

    # Reports are JSON/Markdown pairs sharing a stem; prune by pair so
    # a report never loses only one half. Age/count judged on the JSON
    # (or the Markdown when a pair is already incomplete).
    pairs = {}
    for mtime, path in _managed_files(data_dir / 'reports', {'.json', '.md'}):
        pairs.setdefault(path.stem, []).append((mtime, path))
    ordered = sorted(pairs.values(), key=lambda pair: max(m for m, _ in pair),
                       reverse=True)
    report_files = [(max(m for m, _ in pair), pair) for pair in ordered]
    gone = []
    for index, (mtime, pair) in enumerate(report_files):
        too_many = settings['reports'] and index >= settings['reports']
        too_old = (settings['report_days']
                   and now_epoch - mtime > settings['report_days'] * _DAY)
        if index == 0 or not (too_many or too_old):
            continue
        for _, path in pair:
            gone.append(path)
            if not dry_run:
                try:
                    path.unlink()
                except OSError:
                    gone.pop()
    removed['reports'] = gone

    diagnostic_files = _managed_files_recursive(
        data_dir / 'diagnostics', {'.jsonl'})
    removed['diagnostics'] = _prune(
        diagnostic_files,
        keep=settings['diagnostics'], max_age_days=settings['diagnostic_days'],
        now_epoch=now_epoch, dry_run=dry_run)
    # Retained logs still need a size bound: the worker/replay logs
    # are single append-only files that count/age caps never shrink
    # (the newest file is always kept). Trim to the newest lines.
    max_bytes = settings.get('diagnostic_max_bytes',
                             10 * 1024 * 1024)
    gone = set(removed['diagnostics'])
    trimmed = []
    for _, path in diagnostic_files:
        if path in gone:
            continue
        try:
            oversized = bool(max_bytes) and path.stat().st_size > max_bytes
        except OSError:
            oversized = False
        if oversized and (dry_run or trim_jsonl(path, max_bytes)):
            trimmed.append(path)
    removed['diagnostics_trimmed'] = trimmed
    if not dry_run:
        # Drop nested directories the prune emptied (deepest first);
        # the diagnostics root itself stays.
        root = data_dir / 'diagnostics'
        if root.is_dir() and not root.is_symlink():
            for current, dirs, _files in os.walk(root, topdown=False):
                if Path(current) != root and not os.path.islink(current):
                    try:
                        os.rmdir(current)
                    except OSError:
                        pass
    for name in ('price_history_cache', 'public_cache'):
        removed[name] = _prune(
            _managed_files(data_dir / name, {'.json'}),
            keep=settings['cache_files'], max_age_days=settings['cache_days'],
            now_epoch=now_epoch, dry_run=dry_run)
    return removed


def strip_diagnostics(report):
    """Copy of a report without unverified diagnostic material.

    Removes every ``diagnostics`` block (model-call logs, runtime
    fingerprint), every ``diagnostic_draft`` / ``unverified_output``
    (unverified model output) and every ``model_calls`` log (e.g.
    ``research_v2.model_calls``) at any depth, not only at the top
    level. Verified findings,
    sources and partial/complete labelling are untouched.
    """
    def clean(value):
        if isinstance(value, dict):
            return {key: clean(item) for key, item in value.items()
                    if key not in ('diagnostic_draft', 'diagnostics',
                                   'model_calls', 'unverified_output')}
        if isinstance(value, list):
            return [clean(item) for item in value]
        return value

    return clean(copy.deepcopy(report))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    prune = sub.add_parser('prune', help='보존 정책 적용')
    prune.add_argument('--data-dir', type=Path,
                       default=Path(os.getenv('EQUITY_DATA_DIR')
                                    or Path(__file__).resolve().parent / 'data'))
    prune.add_argument('--dry-run', action='store_true')
    export = sub.add_parser('export-report',
                            help='진단(미검증 출력)을 제외하고 보고서 내보내기')
    export.add_argument('report', type=Path)
    export.add_argument('output', type=Path)
    export.add_argument('--include-diagnostics', action='store_true',
                        help='미검증 진단까지 포함 (기본은 제외)')
    args = parser.parse_args(argv)
    if args.command == 'prune':
        removed = prune_data_dir(args.data_dir.expanduser(), dry_run=args.dry_run)
        for name, paths in removed.items():
            action = '축소' if name.endswith('_trimmed') else '삭제'
            print(name, len(paths), action + ' 예정' if args.dry_run else action)
        return 0
    report = json.loads(args.report.expanduser().read_text(encoding='utf-8'))
    if not args.include_diagnostics:
        report = strip_diagnostics(report)
    write_private(args.output.expanduser(), report)
    print(args.output, '(진단 포함)' if args.include_diagnostics else '(진단 제외)')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
