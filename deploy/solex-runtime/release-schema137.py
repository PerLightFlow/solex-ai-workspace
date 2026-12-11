#!/usr/bin/env python3
"""Rehearse, apply, or roll back a SOLEX application release on schema 137."""
import argparse
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import time
from urllib.parse import quote

from api_client import API, Client, save_json
from docker_control import (
    ALLOWED, APP, FRONTEND, POSTGRES, action, clone, docker, exists, inspect,
    inspect_image, remove, rename, root_helper, wait_health,
)
from permission_sources_check import run as check_permissions

PACKAGE = Path(__file__).resolve().parent
BASE = ALLOWED / 'build-cache'
APPS = (APP, FRONTEND)
BACKGROUND = tuple('weknora-native-' + name + '-1'
                   for name in ('postgres', 'redis', 'docreader', 'embedding', 'searxng'))
PUBLIC = 'http://192.168.85.199:8080'
CANDIDATE_API = 'http://127.0.0.1:18084'
CANDIDATE_UI = 'http://127.0.0.1:18085'
SCHEMA = {'version': 137, 'dirty': False}
REVISION_LABEL = 'org.opencontainers.image.revision'


def command(*args, timeout=300, **kwargs):
    result = subprocess.run(args, stderr=subprocess.PIPE, timeout=timeout, **kwargs)
    if result.returncode:
        raise RuntimeError(f'{args[0]} {args[1]} failed (exit {result.returncode}); output omitted')
    return result.stdout


def db_command(verb, *args, **kwargs):
    return command('docker', 'exec', '-i', POSTGRES, verb, '-U', 'weknora', *args, **kwargs)


def query(statement, database='weknora'):
    return db_command('psql', '-X', '-d', database, '-At', '-v', 'ON_ERROR_STOP=1',
                      input=statement.encode(), stdout=subprocess.PIPE)


def check_schema(database='weknora'):
    actual = json.loads(query("SELECT json_build_object('version',version,'dirty',dirty) FROM schema_migrations;", database))
    if actual != SCHEMA:
        raise RuntimeError('Daily releases require clean PostgreSQL schema 137')
    if query('SELECT 1 FROM solex_space_migration_state WHERE id=1 AND completed_at IS NOT NULL;',
             database).strip() != b'1':
        raise RuntimeError('Account-space migration is incomplete')


def metadata(package):
    command('sha256sum', '--check', '--status', 'SHA256SUMS', cwd=package, stdout=subprocess.PIPE)
    meta = json.loads((package / 'release.json').read_text())
    rev = meta['source_revision']
    if (
        not re.fullmatch(r'[a-f0-9]{40}', rev)
        or meta['release_id'] != 'solex-runtime-' + rev[:12]
        or meta['app_image'] != 'solex/solex-app:' + rev[:12]
        or meta['ui_image'] != 'solex/solex-ui:managed-' + rev[:12]
        or meta['authorization_model'] != 'account_spaces_v1'
        or (meta['postgres_schema_before'], meta['postgres_schema_after']) != (137, 137)
        or any(not re.fullmatch(r'[a-f0-9]{64}', meta[k]) for k in ('backend_sha256', 'dist_sha256'))
    ):
        raise ValueError('Expected an account-space 137-to-137 release package')
    return meta


def ui_checks(package):
    # prepare-release ships the frontend deployer's existing readiness checks.
    spec = importlib.util.spec_from_file_location('ui_release_checks', package / 'ui_release_checks.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def image_details(ref):
    image = inspect_image(ref)
    revision = (image['Config'].get('Labels') or {}).get(REVISION_LABEL, '')
    if not re.fullmatch(r'[a-f0-9]{40}', revision):
        raise RuntimeError('Image does not declare a full source revision')
    return {'ref': ref, 'id': image['Id'], 'revision': revision}


def image_pair(refs):
    return {name: image_details(ref) for name, ref in zip(APPS, refs, strict=True)}


def installed_images(require_running=True):
    images = image_pair([inspect(name)['Config']['Image'] for name in APPS])
    verify_running_images(images, require_running)
    return images


def verify_running_images(images, require_running=True):
    for name, image in images.items():
        live = inspect(name)
        if live['Image'] != image['id'] or (require_running and not live['State']['Running']):
            raise RuntimeError(f'{name} does not run the expected immutable image')


def background_identity():
    result = {}
    for name in BACKGROUND:
        service = inspect(name)
        if not service['State']['Running']:
            raise RuntimeError(f'{name} is not running')
        result[name] = (service['Id'], service['Image'], service['State']['StartedAt'], service['RestartCount'])
    return result


def credentials(state):
    return json.loads(root_helper("from pathlib import Path; print(Path('/deployment/admin.json').read_text())", state))


def verify_api(base, image, login):
    admin = Client(base)
    admin.login(login)
    caps = admin.call('GET', '/system/capabilities')['data']
    info = admin.call('GET', '/system/info')['data']
    if not (caps['user_spaces'] and caps['managed_runtime']):
        raise RuntimeError('Expected account spaces and managed runtime')
    if info.get('db_migration_failed') is not False or info.get('db_migration_error'):
        raise RuntimeError('Application reported a migration failure')
    if info.get('commit_id') != image['revision']:
        raise RuntimeError('Backend build revision differs from the selected image')
    admin.call('GET', '/spaces/retention')
    return admin


def effective_access(admin):
    access = {}
    for space in admin.call('GET', '/spaces')['data']:
        for resource in admin.call('GET', '/spaces/' + space['id'] + '/resources')['data']:
            key = (space['id'], resource['kind'], str(resource['source_tenant_id']), resource['id'])
            access['/'.join(key)] = {k: resource['access'][k] for k in ('read', 'edit', 'download', 'manage')}
    return access


def authorization_records():
    fingerprints = {}
    for table in ('solex_space_members', 'solex_space_resources', 'solex_space_grants', 'solex_space_state'):
        statement = (
            "SELECT json_build_object('count',count(*),'hash',"
            "md5(COALESCE(string_agg(row_to_json(t)::text,'' ORDER BY row_to_json(t)::text),''))) FROM "
            + table + ' t;'
        )
        fingerprints[table] = json.loads(query(statement))
    return fingerprints


def migration_digest(image):
    # Validate migration contents even if the application has stopped.
    script = ('cd /app/migrations; test -d versioned; test -d sqlite; '
              'find versioned sqlite -type f -name "*.sql" -print '
              '| LC_ALL=C sort | xargs sha256sum | sha256sum')
    return command('docker', 'run', '--rm', '--pull=never', '--read-only', '--network', 'none',
                   '--entrypoint', 'sh', image['id'], '-ec', script,
                   stdout=subprocess.PIPE).decode().split()[0]


def bindings(port, internal_port):
    return {f'{internal_port}/tcp': [{'HostIp': '127.0.0.1', 'HostPort': str(port)}]}


def rehearse(package, state, meta, ui):
    check_schema()
    old = installed_images()
    before = background_identity()
    login = credentials(state)
    refs = (meta['app_image'], meta['ui_image'])
    if any(ref in [image['ref'] for image in old.values()] for ref in refs):
        raise RuntimeError('Use a new release revision; never rebuild a running image tag')
    receipt = state / 'rehearsal.json'
    receipt.unlink(missing_ok=True)
    for name, ref in zip(('app', 'ui'), refs, strict=True):
        with (state / f'build-{name}.log').open('wb') as log:
            command('docker', 'build', '--pull=false', '--network=none',
                    '--build-arg', 'RELEASE_ID=' + meta['release_id'],
                    '--build-arg', 'SOURCE_REVISION=' + meta['source_revision'],
                    '-t', ref, str(package / name), timeout=600, stdout=log)
    target = image_pair(refs)
    if any(image['revision'] != meta['source_revision'] for image in target.values()):
        raise RuntimeError('Candidate images do not match the package revision')
    migrations = migration_digest(target[APP])
    if migrations != migration_digest(old[APP]):
        raise RuntimeError('Same-schema release changes migration files')

    suffix = meta['source_revision'][:12]
    database = 'solex_release_' + suffix
    redis, app, web = (f'solex-release-{suffix}-{role}' for role in ('redis', 'app', 'frontend'))
    if any(exists(name) for name in (redis, app, web)):
        raise RuntimeError('An isolated container with this release name already exists')
    started = []
    created_db = False
    dump = state / 'rehearsal.pgdump'
    try:
        db_command('createdb', '-T', 'template0', database, stdout=subprocess.PIPE)
        created_db = True
        with dump.open('wb') as output:
            db_command('pg_dump', '-Fc', '--no-owner', '--no-acl', 'weknora', stdout=output, timeout=1800)
        with dump.open('rb') as source:
            db_command('pg_restore', '--exit-on-error', '--no-owner', '--no-acl', '-d', database,
                       stdin=source, stdout=subprocess.PIPE, timeout=1800)
        query("""
            BEGIN;
            UPDATE automations SET enabled=FALSE;
            DELETE FROM automation_runs;
            DELETE FROM session_sandbox_assignments;
            DELETE FROM sandbox_user_machines;
            COMMIT;
        """, database)
        check_schema(database)
        # Rehearsal never inherits production Redis, document volumes or Docker socket.
        with_directory = {}
        for kind in ('redis', 'files', 'docreader'):
            with_directory[kind] = state / kind
            with_directory[kind].mkdir(exist_ok=True)

        def start(original, name, image=None, env=None, mounts=(), ports=None):
            clone(inspect(original), name, image, env, list(mounts), ports or {}, isolated=True)
            started.append(name)
            action(name, 'start')
            wait_health(name)

        start(BACKGROUND[1], redis, mounts=(f"{with_directory['redis']}:/data",))
        start(APP, app, refs[0], {'DB_NAME': database, 'REDIS_ADDR': f'{redis}:6379',
                                'DOCREADER_ADDR': f'{redis}:50051', 'SOLEX_SANDBOX_INSTANCE': app,
                                'FRONTEND_BASE_URL': CANDIDATE_UI},
              (f"{with_directory['files']}:/data/files", f"{with_directory['docreader']}:/tmp/docreader:ro"),
              bindings(18084, 8080))
        start(FRONTEND, web, refs[1], {'APP_HOST': app}, ports=bindings(18085, 80))
        ui.wait_ui(CANDIDATE_UI, expected_revision=target[FRONTEND]['revision'])
        admin = verify_api(CANDIDATE_API, target[APP], login)
        # Only the isolated copy is opened for synthetic account registration.
        admin.call('PUT', '/system/admin/settings/auth.registration_mode', {'value': 'self_serve'})
        proof = check_permissions(CANDIDATE_API, login, state)
        if proof.get('passed') is not True:
            raise RuntimeError('Isolated permission acceptance failed')
        for name, production in ((app, APP), (web, FRONTEND)):
            if inspect(name)['Image'] != target[production]['id']:
                raise RuntimeError('Isolated container used a different image')
        check_schema(database)
        if before != background_identity() or old != installed_images():
            raise RuntimeError('Production service identity changed during rehearsal')
    finally:
        for name in reversed(started):
            remove(name)
        if created_db:
            db_command('dropdb', '--force', database, stdout=subprocess.PIPE)
        dump.unlink(missing_ok=True)
    save_json(receipt, {'release': meta, 'previous': old, 'target': target,
                        'migration_digest': migrations, 'permission_acceptance': proof})
    print('Isolated permission acceptance passed; rehearsal containers and database removed.')


def update_image_settings(state, previous, target, *, check_only=False, allow_already_target=False):
    changes = {key: (previous[name]['ref'], target[name]['ref'])
               for key, name in zip(('WEKNORA_APP_IMAGE', 'WEKNORA_UI_IMAGE'), APPS, strict=True)}
    script = (
        'changes = ' + repr(changes) + '\ncheck_only = ' + repr(check_only) + '\n' +
        'allow_already_target = ' + repr(allow_already_target) + '\n' +
        """import os
from pathlib import Path
import re
import stat
import tempfile

path = Path('/deployment/.env')
st = path.lstat()
if not stat.S_ISREG(st.st_mode):
    raise RuntimeError('Expected a regular .env file')
raw = path.read_bytes()
updated = raw
current = []
for key, (_, new) in changes.items():
    pattern = rb'(?m)^' + key.encode() + rb'=([^\\r\\n]*)'
    matches = re.findall(pattern, raw)
    if len(matches) != 1:
        raise RuntimeError('Expected exactly one saved value per image setting')
    current.append(matches[0])
    updated = re.sub(pattern, lambda _: key.encode() + b'=' + new.encode(), updated)
expected = [old.encode() for old, _ in changes.values()]
desired = [new.encode() for _, new in changes.values()]
if current != expected and not (allow_already_target and current == desired):
    raise RuntimeError('Saved image settings changed')
if not check_only and updated != raw:
    fd, temp = tempfile.mkstemp(prefix='.solex-release-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as f:
            os.fchmod(f.fileno(), stat.S_IMODE(st.st_mode))
            os.fchown(f.fileno(), st.st_uid, st.st_gid)
            f.write(updated)
            f.flush()
            os.fsync(f.fileno())
        if path.read_bytes() != raw:
            raise RuntimeError('Configuration changed during the update')
        os.replace(temp, path)
        if path.read_bytes() != updated:
            raise RuntimeError('Saved image settings changed after the update')
    finally:
        Path(temp).unlink(missing_ok=True)
""")
    helper_image = target[APP] if allow_already_target else previous[APP]
    root_helper(script, state, readonly=check_only, image=helper_image['id'])


def switch_containers(original, target, backup_suffix, verify):
    """Keep stopped originals until verification succeeds, then remove them."""
    backups = {name: f'{name}-before-{backup_suffix}' for name in APPS}
    if any(exists(backup) for backup in backups.values()):
        raise RuntimeError('Release backup container already exists')
    try:
        for name in reversed(APPS):
            action(name, 'stop')
        for name in APPS:
            rename(name, backups[name])
            network = quote(original[name]['HostConfig']['NetworkMode'], safe='')
            docker('POST', f'/networks/{network}/disconnect', {'Container': backups[name], 'Force': True})
            clone(original[name], name, target[name]['ref'])
        verify()
    except BaseException:
        for name in reversed(APPS):
            if not exists(backups[name]):
                continue
            if exists(name):
                remove(name)
            rename(backups[name], name)
            network = original[name]['HostConfig']['NetworkMode']
            if network not in inspect(name)['NetworkSettings']['Networks']:
                aliases = original[name]['NetworkSettings']['Networks'][network].get('Aliases') or []
                docker('POST', f'/networks/{quote(network, safe="")}/connect',
                       {'Container': name, 'EndpointConfig': {'Aliases': aliases}})
        for name in APPS:
            if not inspect(name)['State']['Running']:
                action(name, 'start')
            wait_health(name)
        raise
    # Cleanup is separate from switching. A failed cleanup leaves only a stopped
    # backup container and does not invalidate an accepted release.
    for backup in backups.values():
        try:
            remove(backup)
        except (RuntimeError, OSError):
            print(f'Stopped backup container retained: {backup}')


def publish(state, previous, target, revision, ui, outcome, expected_migrations):
    rollback = outcome == 'rolled-back'
    check_schema()
    if previous != installed_images(require_running=not rollback) or target != image_pair([target[name]['ref'] for name in APPS]):
        raise RuntimeError('Live images or candidate tags changed, rehearse again')
    if any(migration_digest(pair[APP]) != expected_migrations for pair in (previous, target)):
        raise RuntimeError('PostgreSQL/SQLite migrations differ from the checked release')
    update_image_settings(state, previous, target, check_only=True)
    login = credentials(state)
    auth = None if rollback else ui.check_ui(PUBLIC)
    before = background_identity()
    original = {name: inspect(name) for name in APPS}
    report = {'previous': previous, 'target': target, 'migration_digest': expected_migrations, 'schema': SCHEMA}
    journal = state / (outcome + '-pending.json')

    def verify():
        action(APP, 'start')
        wait_health(APP)
        check_schema()
        admin = verify_api(API, target[APP], login)
        if records != authorization_records() or (access is not None and access != effective_access(admin)):
            raise RuntimeError('Effective access or an authorization record changed')
        action(FRONTEND, 'start')
        wait_health(FRONTEND)
        ui.wait_ui(PUBLIC, expected_config=auth if auth is not None else admin.call('GET', '/auth/config'),
                   expected_revision=None if rollback else target[FRONTEND]['revision'])
        verify_running_images(target)
        if before != background_identity():
            raise RuntimeError('A background service changed during the release')
        update_image_settings(state, previous, target)
        save_json(state / (outcome + '.json'), {
            **report, 'completed_at': time.time(), 'authorization_records_unchanged': True,
            'effective_admin_access_compared': access is not None,
            'background_services_unchanged': True,
        })

    # The check uses a consistent reference from immediately before the switch.
    records = authorization_records()
    access = None if rollback else effective_access(verify_api(API, previous[APP], login))
    save_json(journal, report)
    try:
        switch_containers(original, target, revision[:12] + '-' + outcome, verify)
    except BaseException:
        # The helper can persist .env before its result reaches this process.
        # Accept either complete known pair, and keep the journal on conflict.
        update_image_settings(state, target, previous, allow_already_target=True)
        verify_running_images(previous)
        ui.wait_ui(PUBLIC, expected_config=auth)
        save_json(state / (outcome + '-failed.json'), {'restored': previous, 'schema': SCHEMA})
        journal.unlink()
        raise
    journal.unlink()
    print(f'{outcome} complete; application images verified on schema 137.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation', choices=('rehearse', 'apply', 'rollback'))
    args = parser.parse_args()
    if os.environ.get('PYTHONOPTIMIZE') or not __debug__:
        raise RuntimeError('Permission acceptance requires Python assertions')
    os.umask(0o077)
    meta = metadata(PACKAGE)
    ui = ui_checks(PACKAGE)
    state = BASE / ('release-' + meta['release_id'])
    BASE.mkdir(exist_ok=True)
    state.mkdir(mode=0o700, exist_ok=True)
    if state.is_symlink() or state.stat().st_mode & 0o077:
        raise RuntimeError('Release state must be a private directory')
    with (BASE / 'solex-runtime-release.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if any(state.glob('*-pending.json')):
            raise RuntimeError('An interrupted switch requires inspecting its pending receipt before continuing')
        if args.operation == 'rehearse':
            rehearse(PACKAGE, state, meta, ui)
            return
        if args.operation == 'apply':
            proof = json.loads((state / 'rehearsal.json').read_text())
            if proof['release'] != meta or proof['permission_acceptance'].get('passed') is not True:
                raise RuntimeError('Rehearse this exact package before applying')
            previous, target = proof['previous'], proof['target']
        else:
            proof = json.loads((state / 'applied.json').read_text())
            previous, target = proof['target'], proof['previous']
        publish(state, previous, target, meta['source_revision'], ui,
                'applied' if args.operation == 'apply' else 'rolled-back', proof['migration_digest'])


if __name__ == '__main__':
    try:
        main()
    except (OSError, RuntimeError, ValueError, KeyError, AssertionError, subprocess.TimeoutExpired) as error:
        # Messages from local guards are safe. Paths, SQL and server responses
        # from lower layers can contain deployment information.
        if type(error) in (RuntimeError, ValueError):
            raise SystemExit(str(error)) from None
        raise SystemExit(f'Release stopped ({type(error).__name__}); inspect private release state.') from None
