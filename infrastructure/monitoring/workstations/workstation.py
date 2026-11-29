#!/usr/bin/env python3
"""Curated workstation scope, enrollment and daily client (Python 3.11+)."""
import argparse
from contextlib import contextmanager
import datetime as dt
import errno
import fcntl
import fnmatch
from functools import wraps
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import platform
import re
import stat
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import urlsplit, urlunsplit

MANIFEST = '.workstation-backup-manifest.json'
RECEIPT_ROOT = '/.workstation-backup-validation'
KDBX = bytes.fromhex('03d9a29a67fb4bb5')
# ctime comes from a coarse kernel clock; allow for it when explaining churn.
CLOCK_SLACK = 2
PROGRESS_SECONDS = 30
LOG_LOCK = threading.Lock()


@contextmanager
def phase(name):
    """Keep reporting during blocked I/O; never include paths or payloads."""
    started = time.monotonic()
    counters = {}
    stopped = threading.Event()
    def report(event):
        elapsed = time.monotonic() - started
        with LOG_LOCK:
            print(json.dumps({'time': dt.datetime.now(dt.timezone.utc).isoformat(),
                              'phase': name, 'event': event,
                              'elapsed_seconds': round(elapsed, 3), **counters,
                              **({'bytes_per_second': round(counters['bytes_read'] / elapsed)}
                                 if elapsed and 'bytes_read' in counters else {})}),
                  file=sys.stderr, flush=True)
    def heartbeat():
        while not stopped.wait(PROGRESS_SECONDS):
            report('progress')
    report('start')
    worker = threading.Thread(target=heartbeat, daemon=True)
    worker.start()
    outcome = 'complete'
    try:
        yield counters
    except BaseException:
        outcome = 'failed'
        raise
    finally:
        stopped.set()
        worker.join()
        report(outcome)


def timed(name):
    def decorate(function):
        @wraps(function)
        def wrapped(*args, **kwargs):
            with phase(name):
                return function(*args, **kwargs)
        return wrapped
    return decorate


def digest(value):
    return hashlib.sha256(value).hexdigest()


def timestamped(message):
    return f'[{dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")}] {message}'


def atomic(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(prefix='.' + path.name, dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as stream:
            json.dump(value, stream, sort_keys=True)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def read_json(path):
    return json.loads(Path(path).read_text())


def patterns(path):
    return [s for line in Path(path).read_text().splitlines()
            if (s := line.strip()) and not s.startswith('#')]


def excluded(relative, rules):
    # only-file keeps one exact file within its parent; siblings and their trees
    # are omitted before opening them. Other exclusions still apply to that file.
    for rule in rules:
        if rule.startswith('only-file:'):
            keep = rule.removeprefix('only-file:')
            parent, separator, name = keep.rpartition('/')
            if not separator or not name or any(p in ('', '.', '..') for p in keep.split('/')):
                raise ValueError('only-file requires a canonical home-relative file path')
            if relative.startswith(parent + '/') and relative != keep:
                return True
    rules = [rule for rule in rules if not rule.startswith('only-file:')]
    # A slash anchors a rule to home; a bare glob matches any path component.
    # Match anchored globs component by component so '*' cannot cross '/'.
    parts = relative.split('/')
    return any((len(parts) >= len(rule.split('/')) and
                all(fnmatch.fnmatchcase(part, pattern)
                    for part, pattern in zip(parts, rule.split('/')))) if '/' in rule
               else any(fnmatch.fnmatchcase(p, rule) for p in relative.split('/'))
               for rule in rules)


def restic_literal(path):
    """Escape a literal path for a Restic exclude file; line breaks fail closed."""
    if '\n' in path or '\r' in path:
        raise ValueError('excluded path contains a line break')
    # Restic expands $NAME, trims surrounding whitespace and reads \\ as an escape.
    return ''.join('[' + c + ']' if c in '*?[ \t' else {'$': '$$', '\\': '\\\\'}.get(c, c)
                   for c in path)


def restic_glob(pattern):
    """Translate one fnmatch component pattern to Restic's Go glob dialect."""
    result, index = [], 0
    while index < len(pattern):
        c = pattern[index]
        index += 1
        if c == '*':
            # Go reads a '**' component as any depth; fnmatch reads it as '*'.
            if result[-1:] != ['*']:
                result.append('*')
            continue
        if c != '[':
            result.append({'$': '$$', '\\': '\\\\', ' ': '[ ]', '\t': '[\t]'}.get(c, c))
            continue
        # Mirror fnmatch: '[' opens a class only when a later ']' closes it.
        end = index + (pattern[index:index + 1] == '!')
        end = pattern.find(']', end + (pattern[end:end + 1] == ']'))
        if end < 0:
            result.append('[[]')
            continue
        body, index = pattern[index:end], end + 1
        negate, body = ('^', body[1:]) if body.startswith('!') else ('', body)
        body = body.replace('\\', '\\\\').replace('$', '$$')
        if body[:1] in (']', '^'):
            body = '\\' + body
        result.append('[' + negate + body + ']')
    return ''.join(result)


def restic_excludes(home, rules, omissions):
    """Exclude-file lines: the contract rules, then the inventory's omissions.

    Rules keep a matching path out even when it first appears after the
    inventory. Omissions add what rules cannot express (mounts, cache tags,
    sockets). Restic lets the last matching line win, so only-file negations
    come first and every other exclusion still applies to the kept file.
    """
    root = restic_literal(str(home))
    keeps = [rule.removeprefix('only-file:') for rule in rules if rule.startswith('only-file:')]
    lines = [root + '/' + restic_literal(keep.rpartition('/')[0]) + '/*' for keep in keeps]
    # A file kept by one rule but inside another rule's parent stays excluded.
    lines += ['!' + root + '/' + restic_literal(keep) for keep in keeps
              if not excluded(keep, [rule for rule in rules if rule.startswith('only-file:')])]
    for rule in rules:
        if rule.startswith('only-file:'):
            continue
        parts = rule.split('/')
        if not all(parts):
            # An empty component never matches a home-relative path.
            continue
        glob = '/'.join(map(restic_glob, parts))
        if len(parts) > 1:
            lines.append(root + '/' + glob)
        else:
            # Restic reads a leading '!' as a negation.
            lines.append('[!]' + glob[1:] if glob.startswith('!') else glob)
    return lines + [restic_literal(path) for path in omissions]


@contextmanager
def directory_entries(directory):
    """Finish enumeration before yielding; never retry processing child files."""
    for attempt in range(3):
        try:
            with os.scandir(directory) as entries:
                listing = sorted(entries, key=lambda entry: entry.name)
            break
        except OSError as error:
            if error.errno != errno.EINTR:
                raise
            if attempt == 2:
                raise InterruptedError(errno.EINTR,
                                       'directory enumeration interrupted after 3 attempts',
                                       str(directory)) from error
            time.sleep(0.25 * (attempt + 1))
    yield listing


def inventory(home, rules, progress_total=None, progress_label='inventory'):
    with phase('inventory' if progress_label == 'inventory' else progress_label + '-inventory') as counters:
        counters.update(files_completed=0, bytes_read=0, directories_completed=0)
        if progress_total:
            counters['enrollment_files'] = progress_total
        return _inventory(home, rules, counters)


def _inventory(home, rules, counters):
    home = Path(home)
    if home.is_symlink() or not home.is_dir():
        raise ValueError('home must be a real local directory')
    device = home.stat().st_dev
    records, omissions = {}, []

    def walk(directory):
        with directory_entries(directory) as entries:
            for entry in entries:
                path = Path(entry.path)
                relative = path.relative_to(home).as_posix()
                if relative == MANIFEST:
                    continue
                if excluded(relative, rules):
                    omissions.append(str(path))
                    continue
                info = path.lstat()
                if info.st_dev != device or (stat.S_ISDIR(info.st_mode) and os.path.ismount(path)):
                    omissions.append(str(path))
                    continue
                if stat.S_ISDIR(info.st_mode):
                    tag = path / 'CACHEDIR.TAG'
                    if tag.is_file() and not tag.is_symlink():
                        with tag.open('rb') as stream:
                            cached = stream.read(43) == b'Signature: 8a477f597d28d172789f06886806bc55'
                        if cached:
                            omissions.append(str(path))
                            continue
                    records[relative] = {'type': 'dir'}
                    walk(path)
                    counters['directories_completed'] += 1
                elif stat.S_ISREG(info.st_mode):
                    # Reading all bytes also detects privacy failures and cloud placeholders
                    # that cannot be materialized. Never advance on an unreadable source.
                    try:
                        with path.open('rb') as stream:
                            while chunk := stream.read(1024 * 1024):
                                counters['bytes_read'] += len(chunk)
                    except OSError as error:
                        raise OSError(error.errno,
                                      f'inventory read failed: {error.strerror or str(error)}',
                                      str(path)) from error
                    if path.stat().st_size != info.st_size:
                        raise ValueError(f'file changed during inventory: {path}')
                    records[relative] = {'type': 'file', 'size': info.st_size}
                    counters['files_completed'] += 1
                elif stat.S_ISLNK(info.st_mode):
                    records[relative] = {'type': 'symlink', 'linktarget': os.readlink(path)}
                elif stat.S_ISSOCK(info.st_mode):
                    omissions.append(str(path))
                else:
                    raise ValueError(f'unsupported source type: {path}')
    walk(home)
    documents = home / 'Documents'
    database = home / database_path(records, home)
    if documents.is_symlink() or not documents.is_dir() or os.path.ismount(documents):
        raise ValueError('Documents must be a local directory')
    if database.is_symlink() or not database.is_file():
        raise ValueError('Dropbox/ccs.kdbx must be a local regular file')
    with database.open('rb') as stream:
        if stream.read(8) != KDBX:
            raise ValueError('KDBX signature mismatch')
    if not any(p.startswith('Documents/') and r['type'] == 'file' for p, r in records.items()):
        raise ValueError('Documents must contain at least one included regular file')
    return records, omissions


def database_path(records, home):
    """Resolve only Dropbox's known in-home File Provider alias, never traverse it."""
    path = 'Dropbox/ccs.kdbx'
    dropbox = records.get('Dropbox', {})
    if dropbox.get('type') == 'symlink':
        target = 'Library/CloudStorage/Dropbox'
        path = target + '/ccs.kdbx'
    parts = path.split('/')
    for index in range(1, len(parts)):
        if records.get('/'.join(parts[:index]), {}).get('type') != 'dir':
            raise ValueError('KDBX ancestors must be included local directories')
    database = records.get(path, {})
    if database.get('type') != 'file' or database.get('size', 0) < 102400:
        raise ValueError('KDBX missing from scope or below 100 KiB')
    return path


def totals(records, prefix=''):
    files = [r for p, r in records.items() if p.startswith(prefix) and r['type'] == 'file']
    return {'files': len(files), 'bytes': sum(r['size'] for r in files)}


def check_floors(records, contract):
    path = database_path(records, contract['source_roots'][0])
    if path != contract.get('kdbx_path', 'Dropbox/ccs.kdbx'):
        raise ValueError('KDBX path differs from released contract')
    for prefix, floor in contract['floors'].items():
        measured = totals(records, prefix)
        if any(measured[k] < floor[k] for k in ('files', 'bytes')):
            raise ValueError(f'below released floor: {prefix or "home"}')


def churn_tolerance(measured_files, kdbx_path):
    """Paths a snapshot may differ from its pre-backup manifest, fixed at release."""
    return {'maximum_paths': min(1000, measured_files * 5 // 1000),
            'protected_paths': ['Documents', kdbx_path]}


def safe_repository(value):
    """Return a repository URL with any embedded credentials removed."""
    if value.startswith('rest:'):
        prefix, value = 'rest:', value[5:]
    else:
        prefix = ''
    try:
        parsed = urlsplit(value)
        if parsed.scheme and parsed.netloc:
            host = parsed.hostname or ''
            if parsed.port:
                host += ':' + str(parsed.port)
            return prefix + urlunsplit((parsed.scheme, host, parsed.path, parsed.query, parsed.fragment))
    except ValueError:
        pass
    return prefix + '<redacted>'


def drift(expected, actual):
    paths = []
    for path in expected.keys() | actual.keys():
        wanted, found = expected.get(path), actual.get(path)
        if wanted and found and wanted.get('type') == found.get('type') == 'symlink':
            continue
        if wanted != found:
            paths.append(path)
    return sorted(paths)


def check_drift(paths, contract):
    """Contracts released without churn_tolerance (v1) still require an exact match."""
    if not paths:
        return
    tolerance = contract.get('churn_tolerance')
    if not tolerance:
        raise ValueError('manifest does not match actual snapshot listing')
    protected = tolerance['protected_paths']
    if any(p == q or p.startswith(q + '/') for p in paths for q in protected):
        raise ValueError('required content changed during backup')
    if len(paths) > tolerance['maximum_paths']:
        raise ValueError('manifest drift exceeds contract tolerance')


def unexplained(paths, home, since):
    """Return paths the live filesystem does not show changing after `since`.

    A changed or added path must have a later ctime; a vanished one must have a
    nearest surviving ancestor whose ctime is later. An old, unchanged file that
    is missing from the snapshot is an omission, never churn.
    """
    result = []
    for relative in paths:
        path = Path(home) / relative
        while not os.path.lexists(path):
            path = path.parent
        if os.lstat(path).st_ctime < since - CLOCK_SLACK:
            result.append(relative)
    return result


def completion_receipt(sid, tree, contract):
    if not re.fullmatch('[0-9a-f]{64}', sid) or not re.fullmatch('[0-9a-f]{64}', tree):
        raise ValueError('completion receipt requires exact snapshot and tree IDs')
    return {'schema': 1, 'snapshot_id': sid, 'tree': tree,
            'contract': contract['contract'], 'exclusion_sha256': contract['exclusion_sha256'],
            'client_validation': 'passed'}


def publish_receipt(sid, tree, contract, env):
    receipt = completion_receipt(sid, tree, contract)
    # A separate append-only snapshot commits completion AFTER all client checks.
    # Never tag/rewrite the home snapshot or mutate an existing repository object.
    restic('--retry-lock', '15m', 'backup', '--json', '--host', contract['hostname'],
           '--stdin', '--stdin-filename', f'{RECEIPT_ROOT}/{sid}.json',
           input_bytes=json.dumps(receipt, sort_keys=True).encode(), env=env)


def restic(*args, env=None, input_bytes=None):
    command = [os.environ.get('WORKSTATION_RESTIC', '/usr/local/bin/restic'), *map(str, args)]
    operation = next((str(arg) for arg in args if arg in ('version', 'backup', 'ls')), 'command')
    with phase('restic-' + operation) as counters:
        counters.update(stdout_bytes=0, stdout_lines=0)
        chunks, pending = [], b''
        with subprocess.Popen(command, env=env, stdin=subprocess.PIPE if input_bytes is not None else None,
                              stdout=subprocess.PIPE) as process:
            try:
                # Only the small completion receipt uses stdin.
                if input_bytes is not None:
                    process.stdin.write(input_bytes)
                    process.stdin.close()
                while chunk := os.read(process.stdout.fileno(), 64 * 1024):
                    chunks.append(chunk)
                    counters['stdout_bytes'] += len(chunk)
                    counters['stdout_lines'] += chunk.count(b'\n')
                    if operation == 'backup':
                        pending += chunk
                        lines = pending.split(b'\n')
                        pending = lines.pop()
                        for line in lines:
                            try:
                                row = json.loads(line)
                            except (ValueError, UnicodeError):
                                continue
                            if row.get('message_type') in ('status', 'summary'):
                                for key in ('percent_done', 'total_files', 'files_done', 'total_bytes',
                                            'bytes_done', 'total_files_processed', 'total_bytes_processed',
                                            'data_added', 'total_duration'):
                                    value = row.get(key)
                                    if isinstance(value, (int, float)) and not isinstance(value, bool):
                                        counters[key] = value
                code = process.wait()
                if code:
                    raise subprocess.CalledProcessError(code, command)
            except BaseException:
                if process.poll() is None:
                    process.kill()
                process.wait()
                raise
        return b''.join(chunks)


def enroll(args):
    records, _ = inventory(args.home, patterns(args.excludes), progress_label='measure')
    measured = {p: totals(records, p) for p in ('', 'Documents/')}
    value = {'contract': f'workstation-{args.host}-v{args.contract_version}', 'hostname': args.host,
             'enrollment_status': 'measured-unreleased',
             'source_roots': [str(Path(args.home).absolute())],
             'exclusion_sha256': digest(Path(args.excludes).read_bytes()),
             'manifest': str(Path(args.home).absolute() / MANIFEST),
             'required_content': ['Documents', 'Dropbox/ccs.kdbx'],
             'kdbx_path': database_path(records, args.home),
             'measured': measured,
             'floors': {p: {k: math.ceil(n * .8) for k, n in m.items()} for p, m in measured.items()},
             'churn_tolerance': churn_tolerance(measured['']['files'], database_path(records, args.home)),
             'kdbx_minimum_bytes': 102400, 'shrink_baseline_samples': 7,
             'maximum_shrink_percent': 20,
             'measured_at': dt.datetime.now(dt.timezone.utc).isoformat(),
             'platform': platform.system()}
    # O_EXCL protects the proposed immutable release from accidental replacement.
    with open(args.output, 'x') as stream:
        json.dump(value, stream, indent=2)
        stream.write('\n')
    print(json.dumps(measured))


@timed('backup-total')
def backup(config, state):
    contract = read_json(config['contract'])
    if contract.get('enrollment_status') != 'released':
        raise ValueError('client contract has not been released')
    excludes = Path(config['excludes'])
    if digest(excludes.read_bytes()) != contract['exclusion_sha256']:
        raise ValueError('exclusion hash differs from released contract')
    home = Path(contract['source_roots'][0])
    if home != Path.home() or contract['hostname'] != config['host']:
        raise ValueError('client identity differs from released contract')
    if not restic('version').decode().startswith('restic 0.20.0 '):
        raise ValueError('Restic 0.20.0 is required')
    since = time.time()
    env = os.environ.copy()
    credentials = Path(config['credentials'])
    if credentials.stat().st_mode & 0o077:
        raise ValueError('credentials must have mode 0600')
    env.update(read_json(credentials))
    print(timestamped(f'backup: repository {safe_repository(env["RESTIC_REPOSITORY"])}'), flush=True)
    progress_total = contract.get('measured', {}).get('', {}).get('files')
    rules = patterns(excludes)
    records, omissions = inventory(home, rules, progress_total=progress_total,
                                   progress_label='backup')
    check_floors(records, contract)
    manifest = {'contract': contract['contract'], 'exclusion_sha256': contract['exclusion_sha256'],
                'records': records, 'measured': totals(records)}
    with phase('manifest-write'):
        atomic(home / MANIFEST, manifest)
    # Restic gets the contract rules and the exclusions the inventory resolved.
    with tempfile.TemporaryDirectory(prefix='workstation-', dir=state) as temporary:
        skip = Path(temporary) / 'excludes'
        skip.write_text('\n'.join(restic_excludes(home, rules, omissions)) + '\n')
        output = restic('--retry-lock', '15m', 'backup', '--json', '--host', config['host'],
                        '--one-file-system', '--exclude-file', skip, home, env=env)
    summaries = [json.loads(line) for line in output.splitlines()]
    summary = next(v for v in summaries if v.get('message_type') == 'summary')
    sid = summary['snapshot_id']
    # Restic exit 3 is raised above. Detect files added/removed during the scan too.
    raw = restic('--retry-lock', '15m', 'ls', '--json', sid, env=env)
    with phase('listing-decode'):
        nodes = [json.loads(line) for line in raw.splitlines()]
    with phase('comparisons') as counters:
        actual = snapshot_records(nodes, str(home), str(home / MANIFEST))
        paths = drift(records, actual)
        counters.update(nodes_compared=len(actual), changed_paths=len(paths))
    try:
        check_drift(paths, contract)
    except ValueError as error:
        raise ValueError(f'snapshot {sid} differs from inventory ({error}); success not advanced') from error
    # The server holds any snapshot containing excluded content; a path created
    # after the inventory must not pass as churn.
    with phase('exclusion-verification') as counters:
        leaked = [path for path in actual if excluded(path, rules)]
        counters.update(excluded_paths=len(leaked))
    if leaked:
        raise ValueError(f'snapshot {sid} contains {len(leaked)} excluded paths, first {leaked[0]!r}; '
                         'success not advanced')
    # The server re-checks these bounds but cannot see the live filesystem.
    with phase('churn-verification'):
        missing = unexplained(paths, home, since)
    if missing:
        raise ValueError(f'snapshot {sid} differs from inventory at {len(missing)} paths not changed '
                         f'during backup, first {missing[0]!r}; success not advanced')
    if paths:
        print(f'backup: snapshot {sid} accepted {len(paths)} paths changed during backup', file=sys.stderr)
    if contract.get('churn_tolerance'):
        with phase('completion-receipt'):
            publish_receipt(sid, nodes[0]['tree'], contract, env)
    return sid


def snapshot_records(nodes, home, manifest):
    records = {}
    for node in nodes:
        if node.get('struct_type') != 'node' and node.get('message_type') != 'node':
            continue
        path = node['path']
        if not path.startswith('/') or '..' in PurePosixPath(path).parts or str(PurePosixPath(path)) != path:
            raise ValueError('snapshot contains a noncanonical path')
        if path == manifest:
            continue
        if node['type'] == 'dir' and (path == home or home.startswith(path.rstrip('/') + '/')):
            continue
        if not path.startswith(home + '/'):
            raise ValueError('snapshot contains data outside source root')
        relative = path[len(home) + 1:]
        if relative in records:
            raise ValueError('duplicate snapshot path')
        if node['type'] == 'dir':
            records[relative] = {'type': 'dir'}
        elif node['type'] == 'file':
            records[relative] = {'type': 'file', 'size': node['size']}
        elif node['type'] == 'symlink':
            records[relative] = {'type': 'symlink'}
        else:
            raise ValueError('unsupported snapshot node type')
    return records


def daily(args):
    config = read_json(args.config)
    state = Path.home() / '.local/state/workstation-backup'
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (state / 'lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(timestamped('daily: skipped; another run holds the client lock'), file=sys.stderr, flush=True)
            return
        failed = False
        selected = getattr(args, 'tasks', 'all')
        tasks = ('backup', 'documents') if selected == 'all' else (selected,)
        force = bool(getattr(args, 'force', False))
        for task in tasks:
            marker = state / (task + '.json')
            previous = read_json(marker) if marker.exists() else {'time': 0}
            age = time.time() - previous['time']
            if not force and 0 <= age < 86400:
                print(timestamped(f'{task}: skipped; not due'), file=sys.stderr, flush=True)
                continue
            try:
                sid = None
                if task == 'backup':
                    sid = backup(config, state)
                else:
                    subprocess.run(['/usr/local/bin/vault-ingest', 'documents'], check=True)
                atomic(marker, {'time': time.time(), 'snapshot_id': sid})
                failure = state / (task + '-failure.json')
                if failure.exists():
                    failure.unlink()
            except (OSError, ValueError, subprocess.CalledProcessError) as error:
                print(f'{task}: {error}', file=sys.stderr)
                atomic(state / (task + '-failure.json'),
                       {'task': task, 'failed_at': dt.datetime.now(dt.timezone.utc).isoformat(),
                        'error': str(error)})
                failed = True
        if failed:
            raise SystemExit(1)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='action', required=True)
    measure = sub.add_parser('measure')
    measure.add_argument('--host', choices=['ryze', 'm5c'], required=True)
    measure.add_argument('--home', default=str(Path.home()))
    measure.add_argument('--excludes', required=True)
    measure.add_argument('--contract-version', type=int, required=True,
                         help='next unreleased version; released contracts are immutable')
    measure.add_argument('--output', required=True)
    run = sub.add_parser('daily')
    run.add_argument('--config', default=str(Path.home() / '.config/workstation-backup/config.json'))
    run.add_argument('--tasks', choices=['all', 'backup', 'documents'], default='all')
    run.add_argument('--force', action='store_true', help='bypass the selected task due check once')
    args = parser.parse_args()
    enroll(args) if args.action == 'measure' else daily(args)


if __name__ == '__main__':
    main()
