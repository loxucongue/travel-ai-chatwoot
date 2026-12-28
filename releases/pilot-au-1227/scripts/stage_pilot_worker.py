"""Install and exercise an inert pilot release. No unit, Page, proxy or database changes.

Run from the extracted, pinned Git subtree under the shared release lock. The
standby check explicitly has no activation semantics. The first real handoff
also needs a fresh, authorized Page observation, a quiet queue and a new lock.
"""
import argparse
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import pilot_preflight as audit  # noqa: E402

ROOT = audit.ROOT
SCRIPTS = 'releases/pilot-au-1227'
ORIGIN = 'https://github.com/loxucongue/travel-ai-chatwoot.git'
REPO = ROOT / 'releases/repo-context-20261126'
GUARD_BRANCH = 'd2b93b6364b05a060c3fdc1f101cb81e160f4d66'
SHARED = 'd255e2c0ee6e2a83b0be6caf7b2ee79c9a85a76f2863a0db30e054eb9d0ca566'
FILES = 'd2882d550f6eb6d75763587639330ed76b42d6869d220b1ece7900512f0b3cca'
FINGERPRINTS = ('MainPID,ExecMainStartTimestampMonotonic,ExecStart,ControlGroup,User,Group,EnvironmentFiles,'
                'WorkingDirectory,FragmentPath,DropInPaths,KillSignal,KillMode,SendSIGKILL,TimeoutStopUSec')
SAFE_ASSETS = {'route-package.json', 'asset-manifest.json', 'reception-journey-policy.json'}


def require(test, reason):
    if not test:
        raise ValueError(reason)


def run(*args, timeout=25):
    return subprocess.check_output(list(map(str, args)), stderr=subprocess.DEVNULL, timeout=timeout)


def git(*args):
    return run('git', '-C', REPO, *args)


def read(path):
    return json.loads(path.read_bytes(), object_pairs_hook=audit._unique)


def save(path, data):
    with path.open('x', encoding='utf-8') as file:
        json.dump(data, file, ensure_ascii=False, sort_keys=True, indent=2)
        file.write('\n')
        file.flush()
        os.fsync(file.fileno())


def content_hash(root):
    files = {}
    for path in sorted(root.rglob('*')):
        require(not path.is_symlink() and path.resolve() == path, 'linked_source')
        if path.is_dir():
            continue
        require(path.is_file() and path.stat().st_nlink == 1, 'linked_file')
        files[path.relative_to(root).as_posix()] = sha256(path.read_bytes()).hexdigest()
    return audit.fingerprint(files)


def upgrade_module(mode):
    if mode == 'continuous':
        import pilot_continuous_upgrade as prior
    else:
        require(mode is True, 'upgrade_mode')
        import pilot_shared_upgrade as prior
    return prior


def source_pin(source, pin, expected):
    require(re.fullmatch('[a-f0-9]{40}', pin) and re.fullmatch('[a-f0-9]{64}', expected), 'invalid_pin')
    require(REPO.resolve() == REPO and git('remote', 'get-url', 'origin').decode().strip() == ORIGIN, 'repository')
    require(git('rev-parse', '--verify', pin + '^{commit}').decode().strip() == pin, 'candidate_revision')
    parent = git('rev-parse', '--verify', pin + '^1').decode().strip()
    if parent != GUARD_BRANCH:
        import pilot_shared_upgrade as prior
        if parent != prior.PIN:
            prior = upgrade_module('continuous')
        require(parent == prior.PIN and git('rev-list','--parents','-n','1',pin).decode().split()==[pin,parent],
                'candidate_parent')
        delta=set(git('diff','--no-renames','--name-only','-z',parent,pin).decode().strip('\0').split('\0'))
        require(delta=={SCRIPTS+'/'+p for p in prior.AUTHORIZED_SOURCE},'unexpected_upgrade_source')
    names = git('diff', '--no-renames', '--name-only', '-z', GUARD_BRANCH, pin).decode().strip('\0').split('\0')
    require(names and all(name.startswith(SCRIPTS + '/') for name in names), 'release_scope')
    require(content_hash(source) == expected, 'source_fingerprint')
    tree = git('ls-tree', '-rz', pin + ':' + SCRIPTS).decode().strip('\0').split('\0')
    names = []
    for entry in tree:
        mode, name = entry.split('\t')
        require(mode.startswith('100644 blob ') and re.fullmatch('[A-Za-z0-9_/.-]+', name)
                and '..' not in name and not name.startswith('/'), 'git_mode')
        require((source / name).read_bytes() == git('cat-file', 'blob', mode.split()[-1]), 'git_content')
        names.append(name)
    require(sorted(names) == sorted(p.relative_to(source).as_posix() for p in source.rglob('*') if p.is_file()),
            'unexpected_source_files')


def current_settings(*, upgrade=False):
    with closing(sqlite3.connect(audit.DATABASE.as_uri() + '?mode=ro', uri=True, timeout=1)) as db:
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        require(db.execute('PRAGMA query_only').fetchone()[0] == 1, 'readonly')
        rows = db.execute('SELECT value FROM app_settings WHERE key=?', ('route_reception_config',)).fetchall()
        require(len(rows) == 1, 'route_selection')
        active = set(json.loads(rows[0][0])['routing']['enabled_route_variants'])
        require({'peach_9d_2027', 'peach_11d_2027'} <= active, 'missing_products')
        if upgrade:
            upgrade_module(upgrade).check_rows(db)
        else:
            require(not db.execute("SELECT count(*) FROM app_settings WHERE key GLOB 'pilot*' "
                                   "OR key GLOB '*market_release*' OR key GLOB 'market:*'").fetchone()[0], 'existing_market')
        counts = {name: db.execute('SELECT count(*) FROM ' + name).fetchone()[0]
                  for name in ('inbox_bindings', 'chatwoot_connections')}
        counts['live'] = db.execute("SELECT count(*) FROM automation_sessions WHERE environment='live'").fetchone()[0]
        return rows[0][0].encode(), counts


def process_sample():
    info = audit.units()
    stamps = {unit: sha256(run('systemctl', 'show', unit, '-p', FINGERPRINTS)).hexdigest() for unit in audit.UNITS}
    stamps['boot'] = sha256(Path('/proc/sys/kernel/random/boot_id').read_bytes()).hexdigest()
    stamps['receipt'] = sha256((audit.GUARD_RECEIPT / 'progress.json').read_bytes()).hexdigest()
    return info, stamps


def evaluate_host(expected, *, upgrade=False):
    require(audit.host_matches(), 'host')
    health = audit.read_db(audit.DATABASE)
    if upgrade:
        prior = upgrade_module(upgrade)
        if upgrade == 'continuous':
            data = audit._database_checks(health, continuous_admission=prior.guard)
            require(data['continuous_admission'], 'unverified_active_batch')
        else:
            data = audit._database_checks(health, closed_admission=prior.guard)
            require(data['closed_previous_admission'], 'unverified_prior_batch')
        prior.pinned(sys.modules[__name__], HERE.parents[1])
    else:
        data = audit._database_checks(health)
        require(data['no_existing_pilot'], 'existing_pilot')
    require(data['unique_both_engines'] and data['heartbeats'], 'database')
    processes, stamps = process_sample()
    payload, counts = current_settings(upgrade=upgrade)
    stamps['route'] = sha256(payload).hexdigest()
    require(audit.fingerprint(stamps) == expected, 'deployment_site_changed')
    receipt = read(audit.GUARD_RECEIPT / 'progress.json')
    record = read(audit.GUARD_RECEIPT / 'after.json')
    previous = record['files']
    require(receipt['status'] == 'passed' and receipt['commit'] == audit.GUARD_REV
            and receipt['base'] == audit.WORKER_REV and receipt['unchanged_files'] == len(previous) == 791
            and audit.fingerprint(previous) == FILES, 'previous_release')
    worker = processes['china2go-worker']['pid']
    proc = Path('/proc') / str(worker)
    require(audit.owns_lock(worker), 'worker_lock')
    require(audit.fingerprint(receipt['digest']) == audit.GUARD_MOUNTS,'guard_receipt')
    if upgrade:
        prior.baseline_mount(worker)
    else:
        require(audit.mounts_match(proc, receipt['digest'], count=19), 'guard_mounts')
    actual = {}
    for service, desired in (('china2go-worker', audit.GUARD_SOURCE),
                             ('china2go-api', SHARED), ('china2go-playground', SHARED)):
        view = Path('/proc') / str(processes[service]['pid']) / 'root'
        require((view / str(audit.DATABASE).lstrip('/')).samefile(audit.DATABASE), 'db_mount')
        sources = view / str(audit.BACKEND / 'app').lstrip('/')
        count, digest = audit.source_inventory(sources)
        expected_sources = prior.INVENTORY if upgrade and service=='china2go-worker' else (115, desired)
        require((count,digest) == expected_sources, 'current_sources')
        actual[service] = {'sha256': digest, 'count': count}
    require(audit.shared_matches(ROOT, previous) == (True, 791), 'shared_drift')
    require(audit.nginx_matches(record['nginx']), 'nginx_files')
    nginx = subprocess.check_output(['nginx', '-T'], stderr=subprocess.STDOUT, timeout=12).decode()
    require(nginx.rstrip() == record['nginx'].rstrip(), 'nginx_live')
    tunnel = Path('/etc/cloudflared/config.yml').read_text()
    require(tunnel == record['tunnel'] and audit.tunnel_matches(tunnel), 'ingress')
    for name, port in (('nginx', 8080), ('china2go-api', 8000)):
        require(audit.listens(Path('/proc') / str(processes[name]['pid']), port), 'listener')
    for path in ('/v1/health', '/v1/health/ready'):
        data_http = run('curl', '--disable', '--noproxy', '*', '-fsS', '--max-time', 6,
                        'http://127.0.0.1:8000' + path)
        require(json.loads(data_http).get('status') == 'ok', 'json_ready')
    free = shutil.disk_usage(ROOT).free
    available = int(re.search(r'MemAvailable:\s+(\d+)', Path('/proc/meminfo').read_text())[1])
    require(free > 6 * 2**30 and available > 1_120_000, 'capacity')
    require(audit.units() == processes and audit.owns_lock(worker), 'runtime_race')
    # Historical PID and this boot's observed PID are both retained. Do not
    # reinterpret this as the activation check or update any 1.0 receipt.
    result = dict(observed_at=int(time.time()), site=expected, processes=processes, app=actual, database=health,
                  checks=data, counts=counts, original_worker_pid=receipt['pid'], current_worker_pid=worker,
                  baseline=audit.GUARD_REV, mounts=1 if upgrade else len(receipt['digest']), shared_count=len(previous),
                  shared_sha=FILES, config_sha=stamps['route'], memory_available_kib=available,
                  free_mib=free // 2**20, pilot_authorized=False, production_writes=0, selected_page=None)
    if upgrade == 'continuous':
        result.update(retained_authorization=prior.AUTH, existing_members=health['pilot_sessions'] - 1)
    return result, payload, previous



def artifact_files(root):
    static = root / 'data/knowledge/china2go'
    for base in (root / 'backend/data/route-packages', static / 'route-packages'):
        for source in base.rglob('*.json'):
            if source.name in SAFE_ASSETS:
                yield source
    yield static / 'service-knowledge/service-knowledge.json'


def copy_live_sources(proc, target):
    sources = proc / 'root' / str(audit.BACKEND / 'app').lstrip('/')
    for path in sources.rglob('*'):
        if not path.is_file() or '__pycache__' in path.parts:
            continue
        require(path.suffix in ('.py', '.md') and not path.is_symlink(), 'unsafe_baseline')
        dest = target / path.relative_to(sources)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(path.read_bytes().replace(b'\r\n', b'\n'))
    require(audit.source_inventory(target) == (115, audit.GUARD_SOURCE), 'baseline_copy')


def probe_args(name, folder, trial, config_sha):
    # Mount a blank tree over the installation, then allow only this immutable
    # one-shot candidate and its Python interpreter. No production DB or .env.
    limits = ('User=china2go', 'Group=china2go', 'UMask=0077', 'PrivateNetwork=yes', 'PrivateTmp=yes',
              'PrivateDevices=yes', 'ProtectSystem=strict', 'ProtectHome=yes', 'NoNewPrivileges=yes',
              'ProtectProc=invisible', 'ProtectKernelTunables=yes', 'ProtectControlGroups=yes',
              'ProtectKernelModules=yes', 'ProtectKernelLogs=yes', 'RestrictNamespaces=yes',
              'CapabilityBoundingSet=', 'RestrictAddressFamilies=AF_UNIX', 'IPAddressDeny=any',
              'TasksMax=24', 'CPUQuota=45%', 'MemoryMax=448M', 'RuntimeMaxSec=150', 'TimeoutStopSec=10',
              'Nice=15', 'IOWeight=10', 'WorkingDirectory=/tmp', 'InaccessiblePaths=-/etc/china2go-ai',
              f'TemporaryFileSystem={ROOT.as_posix()}:ro',
              f'BindReadOnlyPaths={ROOT.as_posix()}/venv {folder.as_posix()}')
    return ['systemd-run', '--unit', name, '--quiet', '--wait', '--pipe', '--collect',
            *('--property=' + limit for limit in limits), '/usr/bin/env', '-i', 'LANG=C.UTF-8',
            'PATH=/usr/bin:/bin', str(ROOT / 'venv/bin/python'), '-IB', '-X', 'utf8',
            str(HERE / 'verify_au_candidate.py'), str(trial), 'stdin', config_sha]


def sealed_copy(folder):
    import grp

    gid = grp.getgrnam('china2go').gr_gid
    paths = [*folder.rglob('*'), folder]
    require({p.name for p in folder.iterdir()} == {'source', 'worker', 'runtime'}, 'unexpected_release_file')
    for path in paths:
        require(not path.is_symlink() and path.resolve() == path and path.stat().st_uid == 0
                and (path.is_dir() or path.is_file() and path.stat().st_nlink == 1), 'link_in_candidate')
    for path in paths:
        os.chown(path, 0, gid)
        path.chmod(0o550 if path.is_dir() else 0o440)


def test_in_place(home, backup, profile, previous, expected, config_sha):
    trial = home / 'runtime'
    shutil.copytree(home / 'worker', trial)
    manifest = {}
    for source in artifact_files(ROOT):
        require(source.is_file() and not source.is_symlink() and source.resolve() == source, 'route_asset')
        rel = source.relative_to(ROOT)
        dest = trial / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        require(not dest.exists(), 'asset_overlap')
        dest.write_bytes(source.read_bytes())
        manifest[rel.as_posix()] = sha256(dest.read_bytes()).hexdigest()
        require(manifest[rel.as_posix()] == previous[str(source)], 'changed_route_asset')
    require(len(manifest) >= 13, 'incomplete_runtime_assets')
    save(backup / 'mounted-inputs.json', manifest)
    # Transmit the validated reception setting on a pipe. It must never be a
    # group-readable file, including when sealing or sandbox setup fails.
    require(sha256(profile).hexdigest() == config_sha, 'configuration')
    sealed_copy(home)
    unit = 'pilot-au-offline-' + home.name.split('-')[-1]
    args = probe_args(unit, home, trial, config_sha)
    try:
        with (backup / 'isolated.log').open('xb') as errors:
            result = subprocess.run(args, input=profile, stderr=errors, stdout=subprocess.PIPE, timeout=190, check=False)
    finally:
        status = subprocess.run(['systemctl', 'is-active', unit + '.service'], timeout=7, capture_output=True)
        state = status.stdout.decode().strip()
        save(backup / 'probe-exit.json', dict(unit=unit, state=state, returncode=status.returncode))
        require(status.returncode in (3, 4) and state in ('inactive', 'failed', 'unknown'), 'leftover_process')
    require(result.returncode == 0, 'offline_service_failed')
    report = json.loads(result.stdout)
    require(report['cards'] == 96 and report['calendars'] == 1176 and report['menus'] == 9
            and report['isolated_mounts'] is True
            and report['repriced'] == 96 and report['blocked_replays'] == 288
            and not any(report[k] for k in ('production_database', 'customer_sends', 'model_calls', 'bookings'))
            and report['worker_release'] == expected, 'offline_effects_or_version')
    require(state != 'failed', 'failed_probe_unit')
    return report


def compare_samples(start, end):
    unchanged = ('site', 'processes', 'app', 'baseline', 'mounts', 'shared_sha', 'shared_count',
                 'config_sha', 'current_worker_pid')
    require(all(start[k] == end[k] for k in unchanged), 'host_changed_during_staging')
    require(start.get('retained_authorization') == end.get('retained_authorization')
            and start.get('existing_members', 0) <= end.get('existing_members', 0), 'lost_admission')
    require(not any(x.get('pilot_authorized') or x.get('selected_page') is not None for x in (start, end)),
            'unexpected_activation')


def stage_offline(args):
    import fcntl

    require(sys.platform == 'linux' and os.geteuid() == 0 and sys.flags.isolated
            and sys.dont_write_bytecode and __debug__, 'runtime')
    require(audit.host_matches() and re.fullmatch('[a-f0-9]{40}', args.pin), 'target')
    home = ROOT / 'releases' / ('pilot-au-' + args.pin[:12])
    source = home / 'source'
    require(HERE == source / 'scripts' and home.resolve() == home and source.resolve() == source, 'tree_location')
    require((ROOT / 'deploy.lock').is_file() and not (ROOT / 'deploy.lock').is_symlink(), 'lock_file')
    require(home.stat().st_uid == 0 and not home.stat().st_mode & 0o077
            and home.parent.stat().st_uid == 0 and not home.parent.stat().st_mode & 0o022
            and set(home.iterdir()) == {source}, 'release_directory')
    source_pin(source, args.pin, args.source_sha)
    upgrade = 'continuous' if getattr(args, 'from_continuous', False) else bool(getattr(args, 'from_closed', False))
    if upgrade:
        prior = upgrade_module(upgrade)
        require(git('rev-parse', '--verify', args.pin+'^1').decode().strip()==prior.PIN
                and args.worker_sha==prior.AFTER and args.release==prior.RELEASE, 'upgrade_pin')
    os.umask(0o077)
    backup = ROOT / 'backups' / home.name
    require(backup.resolve() == backup and not backup.exists() and not (home / 'worker').exists(), 'immutable_stage')
    with (ROOT / 'deploy.lock').open('rb') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        before, config, previous = evaluate_host(args.site_sha, upgrade=upgrade)
        require(sha256(config).hexdigest() == before['config_sha'], 'profile_sample')
        backup.mkdir(mode=0o700)
        save(backup / 'before.json', before)
        save(backup / 'previous-files.json', previous)
        (backup / 'reception-setting.json').write_bytes(config)
        # Never import the application in the environment that can see production.
        from build_pilot_worker import assemble
        target = home / 'worker'
        if upgrade:
            result = prior.build(target, source)
        else:
            with tempfile.TemporaryDirectory(dir=backup, prefix='baseline-') as tmp:
                snapshot = Path(tmp) / 'app'
                copy_live_sources(Path('/proc') / str(before['current_worker_pid']), snapshot)
                result = assemble(snapshot, target)
        require(result['output_sha'] == args.worker_sha, 'worker_digest')
        clean = audit.check_bundle(target, args.worker_sha)
        save(backup / 'worker-manifest.json', result)
        mid, _, _ = evaluate_host(args.site_sha, upgrade=upgrade)
        compare_samples(before, mid)
        report = test_in_place(home, backup, config, previous, args.release, before['config_sha'])
        save(backup / 'probe.json', report)
        require(audit.check_bundle(target, args.worker_sha) == clean, 'worker_drift')
        require(content_hash(source) == args.source_sha, 'delivery_drift')
        after, _, _ = evaluate_host(args.site_sha, upgrade=upgrade)
        save(backup / 'after.json', after)
        compare_samples(before, after)
        receipt = dict(state='staged_offline', pin=args.pin, source_sha=args.source_sha, site_sha=args.site_sha,
                       worker=clean, probe=report, installed_runtime_sha=content_hash(home / 'runtime'),
                       current_pid=after['current_worker_pid'], previous_pid=after['original_worker_pid'],
                       handed_off=False, page=None, active_members=0, production_writes=0, pilot_authorized=False,
                       processes=after['processes'], original_revision=audit.GUARD_REV, source_view=after['app'],
                       original_receipt_sha=sha256((audit.GUARD_RECEIPT / 'progress.json').read_bytes()).hexdigest(),
                       boot_sha=sha256(Path('/proc/sys/kernel/random/boot_id').read_bytes()).hexdigest(),
                       shared_digest=FILES, config_sha=after['config_sha'], backup='release_configuration_only',
                       verified_at=int(time.time()))
        if upgrade:
            receipt['upgrade_from'] = prior.PIN
            if upgrade == 'continuous':
                receipt.update(retained_authorization=prior.AUTH, existing_members=after['existing_members'],
                               previous_release=prior.PREVIOUS_RELEASE, active_members=after['existing_members'])
            else:
                receipt['closed_authorization'] = prior.CLOSED
        save(backup / 'receipt.json', receipt)
        print(json.dumps(receipt, sort_keys=True))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ('pin', 'site-sha', 'source-sha', 'worker-sha', 'release'):
        parser.add_argument('--' + key, required=True)
    source_mode = parser.add_mutually_exclusive_group()
    source_mode.add_argument('--from-closed', action='store_true')
    source_mode.add_argument('--from-continuous', action='store_true')
    stage_offline(parser.parse_args())
