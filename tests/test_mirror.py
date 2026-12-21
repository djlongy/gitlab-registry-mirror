"""Catalog, sync, export, send and import contracts, with skopeo and the network mocked."""
import hashlib
import io
import json
from xml.etree import ElementTree
import os
import shutil
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import mirror

LOW = 'low.example.internal'


def blob(directory, data, name='{}'):
    payload = json.dumps(data).encode()
    digest = hashlib.sha256(payload).hexdigest()
    directory.mkdir(parents=True, exist_ok=True)
    (directory / name.format(digest)).write_bytes(payload)
    return {'digest': 'sha256:' + digest, 'size': len(payload)}


def image_manifest(directory, name='{}'):
    config = blob(directory, {'architecture': 'amd64', 'os': 'linux'})
    layer = blob(directory, {'test': 'layer'})
    return blob(directory, {'schemaVersion': 2, 'config': config, 'layers': [layer]}, name), layer


def place(stage, directory, root):
    """Name a skopeo dir: copy after its root digest."""
    (directory / 'manifest.json').write_bytes((directory / root['digest'][7:]).read_bytes())
    (directory / root['digest'][7:]).unlink()
    final = stage / 'images' / root['digest'].replace(':', '-')
    final.parent.mkdir(parents=True, exist_ok=True)
    directory.rename(final)
    return final


class FakeGitLab:
    """The generic packages API of project 7, holding the ledger package's uploads."""
    PACKAGES = 'https://git.example/api/v4/projects/7/packages'

    def __init__(self, test):
        self.test, self.uploads, self.deny_delete = test, [], False

    def urlopen(self, request, **_):
        self.test.assertEqual(request.get_header('Job-token'), 'job')
        url, method = request.full_url.removeprefix(self.PACKAGES), request.get_method()
        newest = [u for u in self.uploads if u['file_name'] == 'ledger.json'][-1:]
        if url == '/generic/registry-mirror-ledger/v2/ledger.json' and method == 'PUT':
            self.uploads.append({'id': max([u['id'] for u in self.uploads] + [9]) + 1, 'file_name': 'ledger.json',
                                 'created_at': mirror.datetime.now(mirror.timezone.utc).isoformat(), 'body': request.data})
            return io.BytesIO(b'')
        if url == '/generic/registry-mirror-ledger/v2/ledger.json' and newest:
            return io.BytesIO(newest[0]['body'])
        if url.startswith('?package_type=generic'):
            return io.BytesIO(json.dumps([{'id': 3, 'name': 'registry-mirror-ledger', 'version': 'v2'},
                                          {'id': 4, 'name': 'registry-mirror-ledger-old', 'version': 'v2'}]).encode())
        if url.startswith('/3/package_files?'):
            return io.BytesIO(json.dumps([{k: v for k, v in u.items() if k != 'body'} for u in self.uploads]).encode())
        if url.startswith('/4/'):
            self.test.fail('another package is never touched')
        if url.startswith('/3/package_files/') and method == 'DELETE' and not self.deny_delete:
            self.uploads = [u for u in self.uploads if u['id'] != int(url.rsplit('/', 1)[1])]
            return io.BytesIO(b'')
        raise mirror.urllib.error.HTTPError(request.full_url, 404 if method == 'GET' else 403, 'No', {}, None)

    def __enter__(self):
        self.patches = [mock.patch.dict(os.environ, {'CI_JOB_TOKEN': 'job', 'CI_API_V4_URL': 'https://git.example/api/v4',
                                                     'CI_PROJECT_ID': '7'}),
                        mock.patch.object(mirror.urllib.request, 'urlopen', side_effect=self.urlopen)]
        for patch in self.patches:
            patch.start()
        return self

    def __exit__(self, *_):
        for patch in reversed(self.patches):
            patch.stop()


# A self-signed certificate for MIRROR_CA_BUNDLE tests; no key is needed to trust it.
SELF_SIGNED = '''-----BEGIN CERTIFICATE-----
MIIB4DCCAYWgAwIBAgIUD9HQfIvwfVyrlCwO/Puj5u46j/UwCgYIKoZIzj0EAwIw
JzElMCMGA1UEAwwcbWlycm9yLXRlc3QuZXhhbXBsZS5pbnRlcm5hbDAeFw0yNjEw
MTIwODIwNTlaFw0zNjEwMDkwODIwNTlaMCcxJTAjBgNVBAMMHG1pcnJvci10ZXN0
LmV4YW1wbGUuaW50ZXJuYWwwWTATBgcqhkjOPQIBBggqhkjOPQMBBwNCAASlNz0M
oUmYLl6/y/E8oVNTARRw9Mv9/X6WFYbr8skaQ/Z0RQOTTuR1laMI83jBp35WHwtx
d8CY5LcAW7xV7Slso4GOMIGLMB0GA1UdDgQWBBTZjIOle/IZo1NnERLb9Ki5fgcg
CTAfBgNVHSMEGDAWgBTZjIOle/IZo1NnERLb9Ki5fgcgCTA4BgNVHREEMTAvggls
b2NhbGhvc3SCHG1pcnJvci10ZXN0LmV4YW1wbGUuaW50ZXJuYWyHBH8AAAEwDwYD
VR0TAQH/BAUwAwEB/zAKBggqhkjOPQQDAgNJADBGAiEA+BSTlEeehCz2BGirXusH
Vv66SrqCwzBM/jXHQ+SBHZYCIQCb5HxILz0rk5EbvAFlBOpOI3sNXKzQqCMjVWh5
Y51Iyg==
-----END CERTIFICATE-----
'''


class Registry:
    """A fake pair of registries: tags to digests, and the manifest bytes skopeo would copy."""

    def __init__(self, test):
        self.tags, self.manifests, self.blobs, self.test = {}, {}, {}, test

    def image(self, name):
        raw = json.dumps({'schemaVersion': 2, 'name': name}).encode()
        digest = 'sha256:' + hashlib.sha256(raw).hexdigest()
        self.manifests[digest] = raw
        return digest

    def digest(self, reference, _side=None):
        name = reference.removeprefix('docker://')
        if '@' in name:
            return name.rsplit('@', 1)[1]
        if name not in self.tags:
            raise mirror.MirrorError('skopeo inspect failed: manifest unknown')
        return self.tags[name]

    def copy(self, source, destination, *_sides):
        if source.startswith('oci:'):  # a Helm repository chart's or a provenance image's layout
            layout = Path(source[4:].rsplit(':', 1)[0])
            digest = json.loads((layout / 'index.json').read_text())['manifests'][0]['digest']
            self.blobs.update({'sha256:' + b.name: b.read_bytes() for b in (layout / 'blobs/sha256').iterdir()})
            self.manifests[digest] = self.blobs[digest]
        else:
            digest = self.digest(source) if source.startswith('docker://') else \
                'sha256:' + hashlib.sha256(Path(source[4:], 'manifest.json').read_bytes()).hexdigest()
        if destination.startswith('dir:'):
            Path(destination[4:]).mkdir(parents=True)
            Path(destination[4:], 'manifest.json').write_bytes(self.manifests[digest])
            Path(destination[4:], 'f' * 64).write_bytes(b'shared layer')
            manifest = json.loads(self.manifests[digest])
            for item in [manifest.get('config') or {}, *manifest.get('layers', [])]:
                if item.get('digest') in self.blobs:
                    Path(destination[4:], item['digest'][7:]).write_bytes(self.blobs[item['digest']])
        else:
            self.tags[destination.removeprefix('docker://')] = digest

    def __enter__(self):
        self.patches = [mock.patch.object(mirror, 'raw_digest', side_effect=self.digest),
                        mock.patch.object(mirror, 'copy', side_effect=self.copy)]
        for patch in self.patches:
            patch.start()
        return self

    def __exit__(self, *_):
        for patch in self.patches:
            patch.stop()


class MirrorCase(unittest.TestCase):
    """The environment, fake streams and cli() every test shares."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.stage = self.root / 'stage'
        self.stage.mkdir()
        # Most tests cover the opt-in digest tags and provenance; DefaultsTest covers them off.
        self.env = mock.patch.dict(os.environ, {'MIRROR_REGISTRY': LOW, 'MIRROR_DIGEST_TAGS': 'true',
                                                'MIRROR_PROVENANCE': 'true'}, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)
        for cached in (mirror.ca_files, mirror.cert_dir):
            cached.cache_clear()
            self.addCleanup(cached.cache_clear)
        self.catalog = self.root / 'images.txt'
        self.ledger = self.root.resolve() / '.mirror-ledger.json'
        quiet = mock.patch('sys.stdout', new_callable=io.StringIO)
        self.out = quiet.start()
        self.addCleanup(quiet.stop)
        errors = mock.patch('sys.stderr', new_callable=io.StringIO)
        self.err = errors.start()
        self.addCleanup(errors.stop)

    def cli(self, *args):
        return mirror.main(['--catalog', str(self.catalog), *map(str, args)])

    def two_images(self, registry):
        app, db = registry.image('app'), registry.image('db')
        self.catalog.write_text(f'docker.io/team/app:1.0@{app} team/app\ndocker.io/team/db:2@{db} team/db\n')
        return app, db

    def tar_images(self, tar):
        with tarfile.open(tar) as archive:
            return [(i['source'], i['target'], i['tag']) for i in json.load(archive.extractfile('./export.json'))['images']]

    def exported(self, registry, name='carry.tar', source=f'{LOW}/team/app:1.0'):
        registry.tags[source] = registry.image(source)
        tar = self.root / name
        self.assertEqual(self.cli('export', source, '-o', tar), 0)
        return tar, registry.tags[source]


class MirrorTest(MirrorCase):
    def test_ca_bundle_is_trusted_by_skopeo_curl_and_python_on_top_of_the_system_roots(self):
        self.assertEqual(mirror.options('MIRROR_REGISTRY'), [])
        bundle = self.root / 'certs' / 'ca-bundle.crt'
        bundle.parent.mkdir()
        bundle.write_text(SELF_SIGNED)
        os.chdir(self.root)
        self.addCleanup(os.chdir, Path(__file__).resolve().parents[1])
        os.environ['MIRROR_CA_BUNDLE'] = './certs/ca-bundle.crt'
        mirror.ca_files.cache_clear()
        _, directory, curl = mirror.ca_files()
        curl = Path(curl[1])
        self.assertEqual(mirror.options('MIRROR_REGISTRY', 'dest-', f'docker://{LOW}/team/app:1'),
                         [f'--dest-cert-dir={directory}'])
        # A registry with its own certs.d directory keeps it: MIRROR_CA_BUNDLE is added, never swapped in.
        own = self.root / 'certs.d' / 'reg.example.internal:5000'
        own.mkdir(parents=True)
        (own / 'ca.crt').write_text('their CA')
        (own / 'client.cert').write_text('their client certificate')
        with mock.patch.object(mirror, 'CERTS_D', (self.root / 'missing', self.root / 'certs.d')):
            [flag] = mirror.options(None, 'src-', 'docker://reg.example.internal:5000/team/app:1')
        mixed = Path(flag.split('=', 1)[1])
        self.assertEqual(sorted(p.name for p in mixed.iterdir()), ['ca.crt', 'client.cert', 'mirror-ca-bundle.crt'])
        self.assertEqual((mixed / 'ca.crt').read_text(), 'their CA')
        self.assertEqual((mixed / 'mirror-ca-bundle.crt').read_text(), SELF_SIGNED)
        self.assertEqual(mirror.options(None), [f'--cert-dir={directory}'])
        self.assertEqual((directory / 'ca.crt').read_text(), SELF_SIGNED)
        self.assertTrue(curl.read_text().endswith(SELF_SIGNED))
        system = mirror.ssl.get_default_verify_paths().cafile
        if system and Path(system).is_file():
            self.assertIn(Path(system).read_text().strip()[:200], curl.read_text())
        self.assertGreater(mirror.tls_context().cert_store_stats()['x509_ca'],
                           mirror.ssl.create_default_context().cert_store_stats()['x509_ca'])
        os.environ['MIRROR_REGISTRY_TLS_VERIFY'] = 'false'
        self.assertEqual(mirror.options('MIRROR_REGISTRY'), ['--tls-verify=false'])
        del os.environ['MIRROR_REGISTRY_TLS_VERIFY']
        os.environ['MIRROR_CA_BUNDLE'] = './certs/missing.crt'
        mirror.ca_files.cache_clear()
        with self.assertRaisesRegex(mirror.MirrorError, 'MIRROR_CA_BUNDLE ./certs/missing.crt is not a file'):
            mirror.options('MIRROR_REGISTRY')
        self.assertEqual(self.cli('sync'), 1, 'a bad MIRROR_CA_BUNDLE stops every command before it starts')
        self.assertFalse(self.ledger.exists())

    # Ledger

    def test_the_ledger_is_a_local_file_beside_the_catalog_or_the_package_registry_in_ci(self):
        self.assertEqual(mirror.ledger_location(self.catalog), self.ledger)
        with mock.patch.dict(os.environ, {'MIRROR_LEDGER': '/share/ledger.json'}):
            self.assertEqual(mirror.ledger_location(self.catalog), Path('/share/ledger.json'))
        with mock.patch.dict(os.environ, {'CI_JOB_TOKEN': 'x'}):
            self.assertEqual(mirror.ledger_location(self.catalog), 'gitlab')
            with mock.patch.dict(os.environ, {'MIRROR_LEDGER': 'false'}):
                self.assertEqual(mirror.ledger_location(self.catalog), self.ledger)
        self.assertIsNone(mirror.load_ledger(self.ledger, LOW, create=False))
        ledger = mirror.load_ledger(self.ledger, LOW)
        self.assertEqual(ledger['registry'], LOW)
        mirror.save_ledger(self.ledger, ledger)
        with self.assertRaisesRegex(mirror.MirrorError, 'belongs to low.example.internal'):
            mirror.load_ledger(self.ledger, 'other.example.internal')

    def test_the_ci_ledger_reads_and_writes_one_generic_package_file(self):
        gitlab = FakeGitLab(self)
        with gitlab:
            ledger = mirror.load_ledger('gitlab', LOW)
            ledger['sent']['team/app:1.0'] = {'digest': 'sha256:' + 'a' * 64, 'time': '2026-10-20T00:00:00Z', 'pipeline': ''}
            mirror.save_ledger('gitlab', ledger)
            self.assertEqual(mirror.load_ledger('gitlab', LOW)['sent'], ledger['sent'])

    def test_a_branch_keeps_its_own_ledger_started_from_mains_and_never_writes_mains(self):
        base = FakeGitLab.PACKAGES + '/generic/registry-mirror-ledger'
        main = {'registry': LOW, 'synced': {}, 'sent': {'team/app:1.0': {'digest': 'sha256:' + 'a' * 64}}}
        files = {f'{base}/v2/ledger.json': json.dumps(main).encode()}

        def urlopen(request, **_):
            if request.get_method() == 'PUT':
                files[request.full_url] = request.data
                return io.BytesIO(b'')
            if request.full_url in files:
                return io.BytesIO(files[request.full_url])
            if '?package_type=generic' in request.full_url:
                return io.BytesIO(b'[]')
            raise mirror.urllib.error.HTTPError(request.full_url, 404, 'No', {}, None)

        env = {'CI_JOB_TOKEN': 'job', 'CI_API_V4_URL': 'https://git.example/api/v4', 'CI_PROJECT_ID': '7',
               'CI_DEFAULT_BRANCH': 'main', 'CI_COMMIT_BRANCH': 'feat/scan-sbom', 'CI_COMMIT_REF_SLUG': 'feat-scan-sbom'}
        with mock.patch.dict(os.environ, env), mock.patch.object(mirror.urllib.request, 'urlopen', side_effect=urlopen):
            ledger = mirror.load_ledger('gitlab', LOW)
            self.assertEqual(ledger['sent'], main['sent'])  # its first run starts from main's
            ledger['sent']['team/db:2'] = {'digest': 'sha256:' + 'b' * 64}
            mirror.save_ledger('gitlab', ledger)
            self.assertIn('team/db:2', mirror.load_ledger('gitlab', LOW)['sent'])  # then reads its own
            os.environ['CI_COMMIT_BRANCH'] = 'main'
            self.assertEqual(mirror.ledger_version(), 'v2')
        self.assertEqual(json.loads(files[f'{base}/v2/ledger.json']), main)
        self.assertIn('team/db:2', json.loads(files[f'{base}/v2-feat-scan-sbom/ledger.json'])['sent'])

    def test_an_older_ledger_moves_its_requested_and_tar_sent_digests_into_sent(self):
        app, db = 'sha256:' + 'a' * 64, 'sha256:' + 'b' * 64
        self.ledger.write_text(json.dumps({'registry': LOW, 'synced': {}, 'requested': {'team/app:1.0': app},
                                           'sent': {'team/db:2': db}}))
        ledger = mirror.load_ledger(self.ledger, LOW)
        self.assertEqual(ledger['sent'], {'team/app:1.0': {'digest': app}, 'team/db:2': {'digest': db}})
        self.assertNotIn('requested', ledger)

    def test_saving_the_ci_ledger_prunes_uploads_past_the_window_but_keeps_the_newest_two(self):
        gitlab = FakeGitLab(self)
        gitlab.uploads = [{'id': n, 'file_name': 'ledger.json', 'created_at': f'2026-09-0{n}T00:00:00.000Z',
                           'body': b'{}'} for n in range(1, 6)]
        gitlab.uploads.append({'id': 9, 'file_name': 'other.json', 'created_at': '2026-09-01T00:00:00.000Z'})
        with gitlab:
            mirror.save_ledger('gitlab', {'registry': LOW})  # today: uploads 1 to 5 are all past 7 days
        self.assertEqual([u['id'] for u in gitlab.uploads], [5, 9, 10])  # 10 and 5 are the newest two
        with gitlab, mock.patch.dict(os.environ, {'MIRROR_LEDGER_KEEP_DAYS': '100000'}):
            mirror.save_ledger('gitlab', {'registry': LOW})
        self.assertEqual(len(gitlab.uploads), 4)
        gitlab.deny_delete = True
        with gitlab, mock.patch.object(sys, 'stderr', io.StringIO()) as stderr:
            mirror.save_ledger('gitlab', {'registry': LOW})
        self.assertIn('not pruned: DELETE', stderr.getvalue())
        self.assertEqual(len(gitlab.uploads), 5)

    def test_retention_prunes_only_old_superseded_send_records_never_a_current_one(self):
        a, b = 'sha256:' + 'a' * 64, 'sha256:' + 'b' * 64
        now = mirror.datetime(2027, 1, 1, tzinfo=mirror.timezone.utc)  # cutoff at 365 days is 2026-01-01
        ledger = {
            'registry': LOW,
            'synced': {'team/app:1.0': {'pin': 'p', 'digest': a, 'tags': ['1.0', 'latest']}},
            'sent': {
                'team/app:1.0': {'digest': a, 'time': '2025-06-01T00:00:00Z'},   # old but still current: keep
                'team/app:latest': {'digest': a, 'time': '2025-06-01T00:00:00Z'},  # current via tags: keep
                'team/gone:5': {'digest': b, 'time': '2025-06-01T00:00:00Z'},     # old and superseded: prune
                'team/new:2': {'digest': b, 'time': '2026-12-01T00:00:00Z'},      # superseded but recent: keep
                'team/legacy:1': {'digest': b},                                   # no time, age unknown: keep
            },
        }
        self.assertEqual(mirror.stale_sent(ledger, now), ['team/gone:5'])
        with mock.patch.dict(os.environ, {'MIRROR_LEDGER_RETENTION_DAYS': '0'}):
            self.assertEqual(mirror.stale_sent(ledger, now), [])  # 0 keeps forever
        self.assertEqual(mirror.prune_sent(ledger, now), ['team/gone:5'])
        self.assertEqual(set(ledger['sent']), {'team/app:1.0', 'team/app:latest', 'team/new:2', 'team/legacy:1'})
        for bad in ('soon', 'nan', 'inf'):  # nan would prune recent records; each fails before request posts
            with mock.patch.dict(os.environ, {'MIRROR_LEDGER_RETENTION_DAYS': bad}):
                with self.assertRaisesRegex(mirror.MirrorError, 'MIRROR_LEDGER_RETENTION_DAYS is not a number'):
                    mirror.stale_sent(ledger, now)

    def test_a_ledger_url_gives_a_manual_export_the_pipelines_synced_images_and_is_never_written(self):
        url = 'https://git.example.internal/api/v4/projects/7/packages/generic/registry-mirror-ledger/v2/ledger.json'
        requests = []

        def urlopen(request, **_):
            requests.append((request.get_method(), request.full_url, request.get_header('Private-token')))
            return io.BytesIO(json.dumps(pipeline).encode())

        with Registry(self) as registry:
            self.two_images(registry)
            self.cli('sync')
            pipeline = json.loads(self.ledger.read_text())
            del pipeline['synced']['team/db:2']  # the pipeline has synced app only
            os.environ.update(MIRROR_LEDGER_TOKEN='token', MIRROR_LEDGER=url)
            with mock.patch.object(mirror.urllib.request, 'urlopen', side_effect=urlopen):
                self.assertEqual(self.cli('export', '--all', '-o', self.root / 'manual.tar'), 0)
                self.assertEqual([i[2] for i in self.tar_images(self.root / 'manual.tar')],
                                 ['1.0', mirror.digest_tag('1.0', pipeline['synced']['team/app:1.0']['digest'])])
                self.assertIn('the pipeline has not synced it at this digest; name it to export it anyway: team/db:2',
                              self.err.getvalue())
                self.assertEqual(self.cli('sync'), 0)
        self.assertEqual({r[0] for r in requests}, {'GET'})
        self.assertEqual({r[1:] for r in requests}, {(url, 'token')})
        os.environ['MIRROR_LEDGER'] = url + '-missing'
        with mock.patch.object(mirror.urllib.request, 'urlopen', side_effect=mirror.urllib.error.HTTPError(
                url, 404, 'Not Found', {}, None)):
            self.assertEqual(self.cli('export', '--all'), 1)

    # Sync

    def test_sync_copies_by_digest_records_the_ledger_and_is_idempotent(self):
        with Registry(self) as registry:
            app, db = self.two_images(registry)
            self.assertEqual(self.cli('sync'), 0)
            self.assertEqual(registry.tags, {f'{LOW}/team/app:1.0': app, f'{LOW}/team/app:1.0-{app[7:19]}': app,
                                             f'{LOW}/team/db:2': db, f'{LOW}/team/db:2-{db[7:19]}': db})
            ledger = json.loads(self.ledger.read_text())
            self.assertEqual(ledger['synced']['team/app:1.0'], {'pin': app, 'digest': app, 'tags': ['1.0', f'1.0-{app[7:19]}']})
            with mock.patch.object(mirror, 'copy') as again:
                self.assertEqual(self.cli('sync'), 0)
            again.assert_not_called()
            self.assertIn(f'already in MIRROR_REGISTRY: {LOW}/team/app:1.0@{app}', self.err.getvalue())
            del registry.tags[f'{LOW}/team/db:2']  # deleted or expired: the next run puts it back
            self.assertEqual(self.cli('sync'), 0)
            self.assertIn(f'{LOW}/team/db:2', registry.tags)
            self.assertIn(f'copying: docker.io/team/db@{db} -> {LOW}/team/db:2', self.err.getvalue())

    def webhook(self, registry, token=None, bundle=None, error=None, status=b'200'):
        """Run sync with MIRROR_REQUEST_URL set; curl is mocked. Returns the curl calls and the payload sent."""
        os.environ['MIRROR_REQUEST_URL'] = 'https://nifi.example.internal:9099/contentListener'
        if token:
            os.environ['MIRROR_REQUEST_TOKEN'] = token
        if bundle:
            os.environ['MIRROR_REQUEST_CA_BUNDLE'] = str(bundle)
        sent = []

        def fake(*args):
            if args[0] != 'curl':
                return real(*args)
            if error:
                raise mirror.MirrorError(error)
            path = Path(args[args.index('--upload-file') + 1])
            headers = [args[i + 1] for i, a in enumerate(args) if a == '--header']
            sent.append((args, headers, json.loads(path.read_text()),
                         [Path(h[1:]).read_text() for h in headers if h.startswith('@')]))
            return status

        real = mirror.run
        with mock.patch.object(mirror, 'run', side_effect=fake):
            code = self.cli('sync')
        return code, sent

    def test_a_webhook_reply_other_than_2xx_records_nothing_as_sent(self):
        with Registry(self) as registry:
            self.two_images(registry)
            code, sent = self.webhook(registry, status=b'302')
            self.assertEqual((code, len(sent)), (0, 1), 'sync warns: the copies are done')
            self.assertIn('HTTP 302, not accepted; nothing is recorded as sent', sys.stderr.getvalue())
            self.assertEqual(json.loads(self.ledger.read_text())['sent'], {})
            code, sent = self.webhook(registry)
            self.assertEqual((code, len(sent)), (0, 1), 'the next run posts them again')

    def test_webhook_posts_once_after_a_sync_that_changed_images_as_a_send_delivery(self):
        with Registry(self) as registry:
            app, db = self.two_images(registry)
            code, sent = self.webhook(registry, token='s3cret')
            self.assertEqual(code, 0)
            [(args, headers, body, auth)] = sent
            self.assertEqual(body['registry'], LOW)
            self.assertEqual(body['images'], [{'repository': 'team/app', 'tag': '1.0', 'digest': app},
                                              {'repository': 'team/app', 'tag': f'1.0-{app[7:19]}', 'digest': app},
                                              {'repository': 'team/db', 'tag': '2', 'digest': db},
                                              {'repository': 'team/db', 'tag': f'2-{db[7:19]}', 'digest': db}])
            self.assertEqual(body['references'], f'team/app:1.0\nteam/app:1.0-{app[7:19]}\nteam/db:2\nteam/db:2-{db[7:19]}')
            for header in ('Content-Type: application/json', 'X-Artifact-Type: container-images-request',
                           'X-Artifact-Format: json', 'Filename: container-images-request.json', 'Expect:'):
                self.assertIn(header, headers)
            self.assertTrue(any(h.startswith('X-Sha256: ') for h in headers))
            self.assertEqual(auth, ['Authorization: Bearer s3cret\n'])  # from a file, not the command line
            self.assertNotIn('s3cret', ' '.join(args) + self.out.getvalue() + sys.stderr.getvalue())
            self.assertIn('--max-time', args)
            self.assertEqual(self.err.getvalue().count('posted to NiFi: container-images-request.json'), 1)

    def test_a_branch_prints_the_request_it_would_post_and_posts_nothing(self):
        os.environ.update({'CI_DEFAULT_BRANCH': 'main', 'CI_COMMIT_BRANCH': 'feat/scan-sbom',
                           'CI_COMMIT_REF_SLUG': 'feat-scan-sbom', 'CI_JOB_TOKEN': ''})
        with Registry(self) as registry:
            app, _ = self.two_images(registry)
            code, sent = self.webhook(registry)
            self.assertEqual((code, sent), (0, []))
            self.assertIn('X-Artifact-Type: container-images-request', self.out.getvalue())
            self.assertIn(f'"digest": "{app}"', self.out.getvalue())
            self.assertIn('not posted to NiFi', self.err.getvalue())
            self.assertIn('team/app:1.0', mirror.load_ledger(self.ledger, LOW)['sent'])  # as main's would

    def test_webhook_carries_registry_count_and_no_ci_headers_outside_ci(self):
        with Registry(self) as registry:
            self.two_images(registry)
            code, sent = self.webhook(registry)
            headers = sent[0][1]
            self.assertIn(f'X-Registry: {LOW}', headers)
            self.assertIn('X-Image-Count: 4', headers)
            self.assertFalse([h for h in headers if h.startswith('X-CI-')])
            self.assertTrue(max(map(len, headers)) < 200)  # the image list is in the body only

    def test_webhook_carries_ci_headers_when_set_and_strips_cr_lf(self):
        os.environ.update({'CI_PROJECT_PATH': 'infra/mirror', 'CI_COMMIT_SHA': 'abc123',
                           'CI_PIPELINE_URL': 'https://git.example.internal/p/1\r\nX-Evil: 1', 'CI_JOB_TOKEN': ''})
        with Registry(self) as registry:
            self.two_images(registry)
            code, sent = self.webhook(registry)
            headers = sent[0][1]
            self.assertIn('X-CI-Project: infra/mirror', headers)
            self.assertIn('X-CI-Commit-Sha: abc123', headers)
            self.assertIn('X-CI-Pipeline-Url: https://git.example.internal/p/1X-Evil: 1', headers)
            self.assertFalse([h for h in headers if '\r' in h or '\n' in h])
            os.environ['CI_COMMIT_SHA'] = ' '  # empty after trimming: not sent
            self.assertEqual(list(mirror.ci_attributes()), ['X-CI-Project', 'X-CI-Pipeline-Url'])

    def test_webhook_asks_for_what_it_has_not_asked_for_whether_or_not_sync_copied_it(self):
        with Registry(self) as registry:
            app, db = self.two_images(registry)
            self.assertEqual(self.cli('sync'), 0)  # synced with no webhook set: nothing asked for yet
            code, sent = self.webhook(registry)
            self.assertEqual(len(sent[0][2]['images']), 4)
            ledger = json.loads(self.ledger.read_text())['sent']
            self.assertEqual({k: v['digest'] for k, v in ledger.items()}, {
                'team/app:1.0': app, f'team/app:1.0-{app[7:19]}': app, 'team/db:2': db, f'team/db:2-{db[7:19]}': db})
            self.assertRegex(ledger['team/app:1.0']['time'], r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$')
            code, sent = self.webhook(registry)  # every tag sent already
            self.assertEqual((code, sent), (0, []))
            self.assertIn(f"already sent at {app} on {ledger['team/app:1.0']['time']}", self.err.getvalue())
            with mock.patch.dict(os.environ, {'MIRROR_RESEND_ALL': 'yes', 'CI_PIPELINE_URL': 'https://git.example/p/9'}):
                code, sent = self.webhook(registry)
            self.assertEqual(len(sent[0][2]['images']), 4)
            self.assertEqual(json.loads(self.ledger.read_text())['sent']['team/db:2']['pipeline'], 'https://git.example/p/9',
                             'a resend records its own pipeline')
            del os.environ['MIRROR_REQUEST_URL']
            with mock.patch.object(mirror, 'run', side_effect=AssertionError('no curl')):
                mirror.notify(LOW, [{'repository': 'a', 'tag': '1', 'digest': 'sha256:0'}])  # unset: no post

    def test_a_tag_copied_again_at_a_sent_digest_is_asked_for_again_even_after_a_failed_request(self):
        with Registry(self) as registry:
            app, db = self.two_images(registry)
            self.assertEqual(len(self.webhook(registry)[1][0][2]['images']), 4)
            del registry.tags[f'{LOW}/team/db:2']  # the low registry lost it, so the high one may have too
            code, sent = self.webhook(registry, error='curl: (7) Failed to connect')
            self.assertEqual((code, sent), (0, []))
            self.assertNotIn('team/db:2', json.loads(self.ledger.read_text())['sent'])
            code, sent = self.webhook(registry)  # copied back already: only the ledger brings it back
            self.assertEqual(sent[0][2]['images'], [{'repository': 'team/db', 'tag': '2', 'digest': db}])

    def test_request_names_images_txt_lines_or_references_and_refuses_another_registry(self):
        with Registry(self) as registry:
            app, db = self.two_images(registry)
            self.assertEqual(self.cli('sync'), 0)
            listing = self.root / 'paste.txt'
            listing.write_text(f'# pasted from images.txt\ndocker.io/team/app:1.0@{app} team/app\n')
            os.environ['MIRROR_REQUEST_URL'] = 'https://nifi.example.internal:9099/contentListener'
            with mock.patch.object(mirror, 'notify') as post:
                self.assertEqual(self.cli('request', '-T', listing, 'team/db:2'), 0)
            self.assertEqual(post.call_args[0][1], [{'repository': 'team/db', 'tag': '2', 'digest': db},
                                                    {'repository': 'team/db', 'tag': f'2-{db[7:19]}', 'digest': db},
                                                    {'repository': 'team/app', 'tag': '1.0', 'digest': app},
                                                    {'repository': 'team/app', 'tag': f'1.0-{app[7:19]}', 'digest': app}])
            self.assertEqual(self.cli('request', '-n', 'team/app:1.0'), 0)
            self.assertEqual(self.out.getvalue(), f'would request: {LOW}/team/app:1.0@{app}\n'
                                                  f'would request: {LOW}/team/app:1.0-{app[7:19]}@{app}\n')
            self.out.truncate(0)
            self.out.seek(0)
            self.assertEqual(self.cli('request', '--all', '--dry-run'), 0)
            self.assertEqual(len(self.out.getvalue().splitlines()), 4)
            with mock.patch.object(mirror, 'notify') as post:
                self.assertEqual(self.cli('request', 'other.example.com/team/app:1.0'), 1)
                self.assertEqual(self.cli('request', 'team/app:1.0', 'team/ap:1.0'), 1)
            post.assert_not_called()
            self.assertIn(f'{LOW}/team/ap:1.0 is not in MIRROR_REGISTRY; check the name, nothing was requested',
                          self.err.getvalue())

    def test_webhook_trusts_its_ca_bundle_on_top_of_the_system_roots(self):
        bundle = self.root / 'webhook-ca.pem'
        bundle.write_text(SELF_SIGNED)
        with Registry(self) as registry:
            self.two_images(registry)
            code, sent = self.webhook(registry, bundle=bundle)
        self.assertEqual(code, 0)
        args = sent[0][0]
        pem = Path(args[args.index('--cacert') + 1])
        self.assertIn(SELF_SIGNED, pem.read_text())

    def test_webhook_failure_only_warns(self):
        with Registry(self) as registry:
            self.two_images(registry)
            code, sent = self.webhook(registry, token='s3cret', error='curl POST failed: HTTP 503')
            self.assertEqual(code, 0)
            self.assertIn('warning: webhook not delivered', sys.stderr.getvalue())
            self.assertNotIn('s3cret', sys.stderr.getvalue())
            self.assertEqual(len(registry.tags), 4)

    def test_latest_gets_its_version_tag_but_never_one_the_catalog_pins_or_pinned(self):
        with Registry(self) as registry, mock.patch.object(mirror, 'app_version', return_value='8.10.2'):
            latest, pinned = registry.image('latest'), registry.image('pinned')
            self.catalog.write_text(f'docker.io/bitnami/redis:latest@{latest} team/redis\n')
            self.assertEqual(self.cli('sync'), 0)
            self.assertEqual(registry.tags[f'{LOW}/team/redis:8.10.2'], latest)
            self.catalog.write_text(f'docker.io/bitnami/redis:latest@{latest} team/redis\n'
                                    f'docker.io/bitnami/redis:9.0.0@{pinned} team/redis\n')
            with mock.patch.object(mirror, 'app_version', return_value='9.0.0'):
                self.assertEqual(self.cli('sync'), 0)
                self.assertEqual(registry.tags[f'{LOW}/team/redis:9.0.0'], pinned)
                # The pin's line is removed; latest still does not take the tag the pin established.
                self.catalog.write_text(f'docker.io/bitnami/redis:latest@{latest} team/redis\n')
                ledger = json.loads(self.ledger.read_text())
                ledger['platforms'] = {}
                self.ledger.write_text(json.dumps(ledger))
                self.assertEqual(self.cli('sync'), 0)
            self.assertEqual(registry.tags[f'{LOW}/team/redis:9.0.0'], pinned)

    def test_a_moved_tag_leaves_the_old_image_tagged_by_digest_and_sends_only_the_new_tags(self):
        os.environ['MIRROR_REQUEST_URL'] = 'https://nifi.example.internal/contentListener'
        with Registry(self) as registry, mock.patch.object(mirror, 'notify') as post:
            old, new = registry.image('nginx old'), registry.image('nginx rebuilt')
            self.catalog.write_text(f'docker.io/library/nginx:1.38.1@{old} team/nginx\n')
            self.assertEqual(self.cli('sync'), 0)
            self.assertEqual(self.cli('request'), 0)
            self.catalog.write_text(f'docker.io/library/nginx:1.38.1@{new} team/nginx\n')  # upstream rebuilt the tag
            self.assertEqual(self.cli('sync'), 0)
            self.assertEqual(registry.tags[f'{LOW}/team/nginx:1.38.1'], new)
            self.assertEqual(registry.tags[f'{LOW}/team/nginx:1.38.1-{old[7:19]}'], old, 'the old image stays tagged')
            self.assertEqual(registry.tags[f'{LOW}/team/nginx:1.38.1-{new[7:19]}'], new)
            self.assertEqual(self.cli('request'), 0)
            self.assertEqual(post.call_args[0][1], [{'repository': 'team/nginx', 'tag': '1.38.1', 'digest': new},
                                                    {'repository': 'team/nginx', 'tag': f'1.38.1-{new[7:19]}', 'digest': new}])
            # On the high side the tag moves like a docker push, and the old digest keeps its tag.
            tar = self.root / 'moved.tar'
            self.assertEqual(self.cli('export', 'team/nginx:1.38.1', '-o', tar), 0)
            self.assertEqual([i[2] for i in self.tar_images(tar)], ['1.38.1', f'1.38.1-{new[7:19]}'])
            os.environ['MIRROR_REGISTRY'] = 'high.example.internal'
            registry.tags['high.example.internal/team/nginx:1.38.1'] = old
            registry.tags[f'high.example.internal/team/nginx:1.38.1-{old[7:19]}'] = old
            self.assertEqual(self.cli('import', tar), 0)
            self.assertEqual(registry.tags['high.example.internal/team/nginx:1.38.1'], new)
            self.assertEqual(registry.tags[f'high.example.internal/team/nginx:1.38.1-{old[7:19]}'], old)

    def test_an_image_synced_before_digest_tags_gains_its_tag_from_the_low_registry_and_sends_only_it(self):
        os.environ['MIRROR_REQUEST_URL'] = 'https://nifi.example.internal/contentListener'
        with Registry(self) as registry, mock.patch.object(mirror, 'notify') as post:
            app, _ = self.two_images(registry)
            self.catalog.write_text(f'docker.io/team/app:1.0@{app} team/app\n')
            registry.tags[f'{LOW}/team/app:1.0'] = app
            self.ledger.write_text(json.dumps({'registry': LOW, 'pinned': ['team/app:1.0'],
                                               'platforms': {f'{app}  1.0': [app, ['1.0']]},
                                               'synced': {'team/app:1.0': {'pin': app, 'digest': app, 'tags': ['1.0']}},
                                               'sent': {'team/app:1.0': {'digest': app}}}))
            copies = []
            real = mirror.copy
            with mock.patch.object(mirror, 'copy', side_effect=lambda *a: copies.append(a[:2]) or real(*a)), \
                    mock.patch.object(mirror, 'platform_digest', side_effect=AssertionError('no upstream read')):
                self.assertEqual(self.cli('sync'), 0)
            self.assertEqual(copies, [(f'docker://{LOW}/team/app@{app}', f'docker://{LOW}/team/app:1.0-{app[7:19]}')])
            self.assertEqual(self.cli('request'), 0)
            self.assertEqual(post.call_args[0][1], [{'repository': 'team/app', 'tag': f'1.0-{app[7:19]}', 'digest': app}])
            post.reset_mock()
            self.assertEqual(self.cli('request'), 0)
            post.assert_not_called()

    def test_by_default_sync_keeps_the_upstream_tag_and_an_older_ledger_sends_nothing_again(self):
        del os.environ['MIRROR_DIGEST_TAGS'], os.environ['MIRROR_PROVENANCE']
        os.environ['MIRROR_REQUEST_URL'] = 'https://nifi.example.internal/contentListener'
        with Registry(self) as registry, mock.patch.object(mirror, 'notify') as post:
            app, _ = self.two_images(registry)
            self.catalog.write_text(f'docker.io/team/app:1.0@{app} team/app\n')
            registry.tags[f'{LOW}/team/app:1.0'] = app
            # A ledger from a run that sent 1.0, and from a later one that also made a digest tag and provenance.
            self.ledger.write_text(json.dumps({'registry': LOW, 'pinned': ['team/app:1.0'],
                                               'platforms': {f'{app}  1.0': [app, ['1.0']]},
                                               'synced': {'team/app:1.0': {'pin': app, 'digest': app, 'provenance': app,
                                                                           'tags': ['1.0', f'1.0-{app[7:19]}']}},
                                               'sent': {'team/app:1.0': {'digest': app}}}))
            with mock.patch.object(mirror, 'copy', side_effect=AssertionError('nothing to copy')):
                self.assertEqual(self.cli('sync'), 0)
            post.assert_not_called()
            self.assertEqual(json.loads(self.ledger.read_text())['synced']['team/app:1.0']['tags'], ['1.0'])
            self.assertEqual(self.cli('request'), 0)
            post.assert_not_called()

    def test_by_default_a_platform_image_gets_no_provenance_image(self):
        del os.environ['MIRROR_PROVENANCE']
        with Registry(self) as registry:
            _, amd, _, skopeo, _ = self.platform_index(registry)
            with skopeo:
                self.assertEqual(self.cli('sync'), 0)
            self.assertEqual(registry.tags[f'{LOW}/team/app:1.0'], amd)
            self.assertNotIn('provenance', json.loads(self.ledger.read_text())['synced']['team/app:1.0'])
            self.assertFalse([t for t in registry.tags if t.endswith('.prov')])

    def test_a_digest_tag_fits_the_tag_limit_and_pattern(self):
        digest = 'sha256:' + '0123456789ab' + 'f' * 52
        self.assertEqual(mirror.digest_tag('1.38.1', digest), '1.38.1-0123456789ab')
        longest = mirror.digest_tag('v' * 128, digest)
        self.assertEqual(len(longest), 128)
        self.assertRegex(longest, rf'^{mirror.TAG}$')

    def test_max_size_counts_another_tag_of_an_image_in_the_same_tar_as_free(self):
        images = [{'host': LOW, 'repo': 'team/app', 'tag': t, 'digest': d}
                  for t, d in (('1.0', 'sha256:a'), ('1.0-a', 'sha256:a'), ('2.0', 'sha256:b'))]
        with mock.patch.object(mirror, 'image_bytes', return_value=10):
            self.assertEqual([[i['tag'] for i in g] for g in mirror.groups(images, 5)], [['1.0', '1.0-a'], ['2.0']])

    def test_latest_and_its_version_each_get_a_digest_tag(self):
        with Registry(self) as registry, mock.patch.object(mirror, 'app_version', return_value='8.10.2'):
            latest = registry.image('latest')
            self.catalog.write_text(f'docker.io/bitnami/redis:latest@{latest} team/redis\n')
            self.assertEqual(self.cli('sync'), 0)
            self.assertEqual(json.loads(self.ledger.read_text())['synced']['team/redis:latest']['tags'],
                             ['latest', '8.10.2', f'latest-{latest[7:19]}', f'8.10.2-{latest[7:19]}'])

    def test_pending_lists_what_sync_has_not_copied(self):
        with Registry(self) as registry:
            app, db = self.two_images(registry)
            self.assertEqual(self.cli('pending'), 0)
            self.assertEqual(self.out.getvalue().splitlines(), [f'docker.io/team/app:1.0@{app}', f'docker.io/team/db:2@{db}'])
            self.cli('sync')
            self.out.truncate(0)
            self.out.seek(0)
            self.cli('pending')
            self.assertEqual(self.out.getvalue(), '')
            os.environ['MIRROR_PLATFORM'] = 'linux/amd64'  # a platform change syncs again
            self.cli('pending')
            self.assertEqual(len(self.out.getvalue().splitlines()), 2)

    def test_pending_all_lists_every_source_and_fetches_the_kept_sboms(self):
        with Registry(self) as registry:
            app, db = self.two_images(registry)
            self.cli('sync')
            self.out.truncate(0)
            self.out.seek(0)
            sboms = self.root / 'sbom'
            sboms.mkdir()
            (sboms / f"{db.replace(':', '-')}.cdx.json").write_text('made earlier')
            kept = {f"{app.replace(':', '-')}.cdx.json": b'{"bomFormat": "CycloneDX"}'}
            seen = []

            def request(method, data=None, url=None):
                seen.append(url)
                return kept.get(url.rsplit('/', 1)[1])

            env = {'CI_API_V4_URL': 'https://git.example.internal/api/v4', 'CI_PROJECT_ID': '7'}
            with mock.patch.dict(os.environ, env), mock.patch.object(mirror, 'package_request', side_effect=request):
                self.assertEqual(self.cli('pending', '--all', '--sbom-dir', sboms), 0)
            self.assertEqual(self.out.getvalue().splitlines(), [f'docker.io/team/app:1.0@{app}', f'docker.io/team/db:2@{db}'])
            name = f"{app.replace(':', '-')}"
            self.assertEqual(seen, [f'https://git.example.internal/api/v4/projects/7/packages/generic/registry-mirror-sbom/v1/{name}.cdx.json'],
                             'an SBOM already in the directory is not fetched again')
            self.assertEqual((sboms / f'{name}.cdx.json').read_bytes(), b'{"bomFormat": "CycloneDX"}')
            self.assertEqual((sboms / 'kept.txt').read_text(), f'{name}.cdx.json\n',
                             'report skips what was downloaded; the one made earlier is not listed')
            with mock.patch.dict(os.environ, env), mock.patch.object(
                    mirror, 'package_request', side_effect=mirror.MirrorError('GET x: HTTP 403')):
                (sboms / f'{name}.cdx.json').unlink()
                self.assertEqual(self.cli('pending', '--all', '--sbom-dir', sboms), 0, 'no access: Syft makes it')
            self.assertIn('kept SBOM not read, Syft makes it again: GET x: HTTP 403', self.err.getvalue())
            kept = {f'{name}.cdx.json': b'  \n'}
            with mock.patch.dict(os.environ, env), mock.patch.object(mirror, 'package_request', side_effect=request):
                self.assertEqual(self.cli('pending', '--all', '--sbom-dir', sboms), 0)
            self.assertFalse((sboms / f'{name}.cdx.json').exists(), 'a kept SBOM that is not CycloneDX is not used')
            self.assertEqual((sboms / 'kept.txt').read_text(), f'{name}.cdx.json\n', 'nor listed, so report uploads the new one')
            self.assertIn(f'kept SBOM {name}.cdx.json is not a CycloneDX document', self.err.getvalue())

    def test_sync_prunes_kept_sboms_of_digests_it_no_longer_lists_and_the_old_per_digest_versions(self):
        with Registry(self) as registry:
            app, db = self.two_images(registry)

            def name(digest, kind):
                return f"{digest.replace(':', '-')}.{kind}.json"

            gone = 'sha256:' + 'e' * 64
            files = {1: name(app, 'cdx'), 2: name(app, 'grype'), 3: name(db, 'cdx'), 4: name(gone, 'cdx'), 5: name(gone, 'grype')}
            calls = []

            def request(method, data=None, url=None):
                calls.append((method, url))
                url = url.removeprefix('https://git.example.internal/api/v4/projects/7/packages')
                if url.startswith('?package_type=generic'):
                    return json.dumps([{'id': 30, 'name': 'registry-mirror-sbom', 'version': 'v1'},
                                       {'id': 31, 'name': 'registry-mirror-sbom', 'version': gone.replace(':', '-')},
                                       {'id': 32, 'name': 'registry-mirror-sbom-other', 'version': 'v1'},
                                       {'id': 33, 'name': 'registry-mirror-sbom', 'version': 'v2'}]).encode()
                if url.startswith('/30/package_files?'):
                    return json.dumps([{'id': i, 'file_name': f} for i, f in files.items()]).encode()
                return b''

            env = {'CI_API_V4_URL': 'https://git.example.internal/api/v4', 'CI_PROJECT_ID': '7',
                   'MIRROR_LEDGER_PROJECT': '99'}  # report uploads to CI_PROJECT_ID, so prune does too
            with mock.patch.dict(os.environ, env), mock.patch.object(mirror, 'package_request', side_effect=request):
                self.assertEqual(self.cli('sync'), 0)
            self.assertTrue(all(url.startswith('https://git.example.internal/api/v4/projects/7/packages') for _, url in calls))
            deleted = [url.rsplit('/packages', 1)[1] for method, url in calls if method == 'DELETE']
            self.assertEqual(deleted, ['/30/package_files/4', '/30/package_files/5', '/31'],
                             'only the dropped digest and the old layout go; another package or version is never touched')
            self.assertIn('pruned 2 file(s) of images sync no longer lists, and 1 old per-digest version(s)', self.err.getvalue())
            calls.clear()
            with mock.patch.dict(os.environ, {**env, 'CI_COMMIT_BRANCH': 'try', 'CI_DEFAULT_BRANCH': 'main',
                                              'CI_COMMIT_REF_SLUG': 'try'}), \
                    mock.patch.object(mirror, 'package_request', side_effect=request):
                self.cli('sync')
            self.assertEqual([c for c in calls if c[0] == 'DELETE' or 'registry-mirror-sbom' in c[1]], [],
                             "a test branch's sync never prunes main's SBOMs")
            with mock.patch.dict(os.environ, env), mock.patch.object(
                    mirror, 'package_request', side_effect=mirror.MirrorError('DELETE x: HTTP 403')):
                self.assertEqual(self.cli('sync'), 0, 'a prune that fails only warns')
            self.assertIn('kept SBOMs not pruned: DELETE x: HTTP 403', self.err.getvalue())

    # Export and import

    def test_export_takes_named_images_or_every_synced_one_with_all(self):
        with Registry(self) as registry:
            app, db = self.two_images(registry)
            with self.assertRaises(SystemExit) as usage:
                self.cli('export', '-o', self.root / 'bare.tar')
            self.assertEqual(usage.exception.code, 2)
            self.assertIn('export needs images to copy', self.err.getvalue())
            self.assertEqual(self.cli('export', '--all', '-o', self.root / 'none.tar'), 0)
            self.assertIn('not synced yet, run sync first: team/app:1.0', self.err.getvalue())
            self.assertFalse((self.root / 'none.tar').exists())
            self.cli('sync')
            first = self.root / 'first.tar'
            self.assertEqual(self.cli('export', '--all', '-o', first), 0)
            self.assertEqual([i[2] for i in self.tar_images(first)], ['1.0', f'1.0-{app[7:19]}', '2', f'2-{db[7:19]}'])
            self.assertEqual(self.cli('export', '--all', '-o', self.root / 'again.tar'), 0)
            self.assertEqual(len(self.tar_images(self.root / 'again.tar')), 4, 'export records nothing, so --all repeats')
            with mock.patch.dict(os.environ, {'MIRROR_RESEND_ALL': 'True'}):
                self.assertEqual(self.cli('export', '-o', self.root / 'env-all.tar'), 0)
            self.assertEqual(len(self.tar_images(self.root / 'env-all.tar')), 4)
            new = registry.image('app-1.1')
            self.catalog.write_text(f'docker.io/team/app:1.1@{new} team/app\ndocker.io/team/db:2@{db} team/db\n')
            self.cli('sync')
            self.assertEqual(self.cli('export', '--all', '-o', self.root / 'all.tar'), 0)
            self.assertEqual([i[2] for i in self.tar_images(self.root / 'all.tar')],
                             ['1.1', f'1.1-{new[7:19]}', '2', f'2-{db[7:19]}'])

    def test_export_names_images_from_args_a_list_or_any_registry_and_rewrites_the_base_path(self):
        with Registry(self) as registry:
            registry.tags[f'{LOW}/team/app:1.0'] = registry.image('app')
            registry.tags['other.example.com/team/web:3'] = registry.image('web')
            listing = self.root / 'carry.txt'
            listing.write_text('# carry these\nother.example.com/team/web:3\n')
            tar = self.root / 'named.tar'
            self.assertEqual(self.cli('export', 'team/app:1.0', '--files-from', listing, '-o', tar,
                                      '--rewrite-base-path', 'new-org-dev'), 0)
            self.assertEqual(self.tar_images(tar), [(f'{LOW}/team/app:1.0', 'new-org-dev/app', '1.0'),
                                                    ('other.example.com/team/web:3', 'new-org-dev/web', '3')])
            self.assertEqual(self.cli('export', 'team/app:1.0', '-o', tar), 1)  # never overwrites
            self.assertEqual(mirror.rebase('team/prom/prometheus', 'new-org'), 'new-org/prom/prometheus')
            self.assertEqual(mirror.rebase('team/app', None), 'team/app')
            with self.assertRaises(mirror.MirrorError):
                mirror.rebase('team/app', 'Bad Org')

    def test_copy_retries_long_enough_to_outlast_a_quay_blob_lock(self):
        with mock.patch.object(mirror, 'run') as run:
            mirror.copy('docker://a.example.com/x/y@sha256:' + '0' * 64, 'dir:/tmp/out')
            self.assertIn('--retry-times=7', run.call_args.args)
            with mock.patch.dict(os.environ, {'MIRROR_RETRY_TIMES': '2'}):
                mirror.copy('docker://a.example.com/x/y@sha256:' + '0' * 64, 'dir:/tmp/out')
            self.assertIn('--retry-times=2', run.call_args.args)

    def rate_limited(self, *results):
        """Run skopeo inspect through run() against scripted results, on a clock only time.sleep moves."""
        clock = [0.0]
        with mock.patch.object(mirror, 'rate_limit_deadline', None), \
                mock.patch.object(mirror.subprocess, 'run', side_effect=results) as ran, \
                mock.patch.object(mirror.time, 'monotonic', side_effect=lambda: clock[0]), \
                mock.patch.object(mirror.time, 'sleep', side_effect=lambda s: clock.__setitem__(0, clock[0] + s)) as slept:
            try:
                return mirror.run('skopeo', 'inspect', 'docker://docker.io/library/x:1'), ran, slept
            except mirror.MirrorError as error:
                return error, ran, slept

    # What skopeo 1.24 prints once its own Retry-After waits run out.
    LIMITED = mock.Mock(returncode=1, stdout=b'', stderr=b'fetching manifest 1 in docker.io/library/x: pinging container '
                        b'registry docker.io: toomanyrequests: You have reached your pull rate limit.')

    def test_a_rate_limit_is_waited_out_then_succeeds(self):
        result, ran, slept = self.rate_limited(self.LIMITED, self.LIMITED, mock.Mock(returncode=0, stdout=b'{}', stderr=b''))
        self.assertEqual(result, b'{}')
        self.assertEqual(ran.call_count, 3)
        first, second = (c.args[0] for c in slept.call_args_list)
        self.assertTrue(7.5 <= first <= 15 and 15 <= second <= 30, 'backoff doubles, with jitter')
        result, ran, slept = self.rate_limited(mock.Mock(returncode=1, stdout=b'', stderr=b'manifest unknown'))
        self.assertIsInstance(result, mirror.MirrorError)
        slept.assert_not_called()  # any other failure is not retried here

    def test_a_dropped_connection_is_tried_again_a_few_times_then_fails(self):
        dropped = mock.Mock(returncode=1, stdout=b'', stderr=b'pinging container registry registry-1.docker.io: Get '
                            b'"https://registry-1.docker.io/v2/": net/http: TLS handshake timeout')
        result, ran, slept = self.rate_limited(dropped, mock.Mock(returncode=0, stdout=b'{}', stderr=b''))
        self.assertEqual((result, ran.call_count, slept.call_count), (b'{}', 2, 1))
        result, ran, slept = self.rate_limited(*[dropped] * 10)
        self.assertIsInstance(result, mirror.MirrorError)
        self.assertIn('TLS handshake timeout', str(result))
        self.assertEqual(ran.call_count, len(mirror.NETWORK_RETRIES) + 1)

    def test_an_empty_image_index_is_named_as_a_wrong_pin(self):
        empty = json.dumps({'schemaVersion': 2, 'mediaType': 'application/vnd.oci.image.index.v1+json', 'manifests': []})
        with mock.patch.dict(os.environ, {'MIRROR_PLATFORM': 'linux/amd64'}), \
                mock.patch.object(mirror, 'run', return_value=empty.encode()), \
                self.assertRaisesRegex(mirror.MirrorError, 'lists no images; the pin is wrong'):
            mirror.platform_digest('docker://docker.io/library/nginx@sha256:' + 'e' * 64, 'sha256:' + 'e' * 64, None)

    def test_a_persistent_rate_limit_gives_up_once_the_wait_budget_is_spent(self):
        os.environ['MIRROR_RATE_LIMIT_WAIT'] = '600'
        result, ran, slept = self.rate_limited(*[self.LIMITED] * 50)
        self.assertIsInstance(result, mirror.MirrorError)
        self.assertIn('toomanyrequests', str(result))
        self.assertIn('MIRROR_RATE_LIMIT_WAIT is spent', str(result))
        self.assertLessEqual(sum(c.args[0] for c in slept.call_args_list), 600)
        self.assertTrue(all(c.args[0] <= 300 for c in slept.call_args_list), 'each backoff is capped')
        self.assertLess(ran.call_count, 50)
        for bad in ('abc', 'inf', 'nan', '-1'):
            with mock.patch.dict(os.environ, {'MIRROR_RATE_LIMIT_WAIT': bad}), self.assertRaises(SystemExit):
                self.cli('list')  # refused before any work, as a usage error

    def test_sync_finishes_the_other_images_and_fails_at_the_end_naming_the_one_that_failed(self):
        with Registry(self) as registry:
            app, db = self.two_images(registry)
            real = registry.copy

            def limited(source, destination, *sides):
                if 'team/app' in source:
                    raise mirror.MirrorError('skopeo copy failed: toomanyrequests: You have reached your pull rate limit')
                real(source, destination, *sides)
            with mock.patch.object(mirror, 'copy', side_effect=limited):
                self.assertEqual(self.cli('sync'), 3)  # a warning: the other image synced
            self.assertEqual(registry.tags, {f'{LOW}/team/db:2': db, f'{LOW}/team/db:2-{db[7:19]}': db})
            ledger = json.loads(self.ledger.read_text())
            self.assertEqual(list(ledger['synced']), ['team/db:2'])
            self.assertIn('1 of 2 image(s) not synced:\n  team/app:1.0: skopeo copy failed: toomanyrequests',
                          self.err.getvalue())
            self.assertEqual(self.cli('sync'), 0)  # the next run copies what the last one missed
            self.assertEqual(registry.tags[f'{LOW}/team/app:1.0'], app)
            with mock.patch.object(mirror, 'copy', side_effect=mirror.UsageError('bad setting')) as copied:
                del registry.tags[f'{LOW}/team/app:1.0'], registry.tags[f'{LOW}/team/db:2']
                with self.assertRaises(SystemExit):
                    self.cli('sync')
            self.assertEqual(copied.call_count, 1, 'a usage error stops sync at the first image')

    def test_the_scan_lists_what_sync_put_in_the_registry_and_request_holds_what_it_blocked(self):
        with Registry(self) as registry:
            app, db = self.two_images(registry)
            self.assertEqual(self.cli('sync'), 0)
            self.assertEqual(self.cli('pending', '--synced'), 0)
            self.assertEqual(self.out.getvalue(), f'{LOW}/team/app:1.0@{app}\n{LOW}/team/db:2@{db}\n')
            hold = self.root / 'blocked.txt'
            hold.write_text(f'{LOW}/team/app:1.0@{app}\n')
            os.environ['MIRROR_REQUEST_URL'] = 'https://nifi.example.internal:9099/contentListener'
            with mock.patch.object(mirror, 'notify') as post:
                self.assertEqual(self.cli('request', '--hold', hold), 3)
            self.assertEqual([i['repository'] for i in post.call_args[0][1]], ['team/db', 'team/db'])
            self.assertIn('2 image tag(s) held, not sent:\n  team/app:1.0\n  team/app:1.0-', self.err.getvalue())
            self.out.truncate(0)
            self.out.seek(0)
            self.assertEqual(self.cli('pending', '--synced'), 0)  # held, so the next pipeline scans it again
            self.assertEqual(self.out.getvalue(), f'{LOW}/team/app:1.0@{app}\n')
            self.out.truncate(0)
            self.out.seek(0)
            self.assertEqual(self.cli('pending', '--synced', '--all'), 0)
            self.assertEqual(len(self.out.getvalue().splitlines()), 2)

    def test_a_person_holds_an_image_by_name_and_a_mistyped_name_sends_nothing(self):
        with Registry(self) as registry:
            self.two_images(registry)
            self.assertEqual(self.cli('sync'), 0)
            hold = self.root / 'held.txt'
            os.environ['MIRROR_REQUEST_URL'] = 'https://nifi.example.internal:9099/contentListener'
            hold.write_text(f'{LOW}/team/app:1.0\n')
            with mock.patch.object(mirror, 'notify') as post:
                self.assertEqual(self.cli('request', '--hold', hold), 3)
            self.assertEqual([i['repository'] for i in post.call_args[0][1]], ['team/db', 'team/db'],
                             'the digest tag of a held image is held with it')
            hold.write_text(f'{LOW}/team/db:9\n')
            with mock.patch.object(mirror, 'notify') as post:
                self.assertEqual(self.cli('request', '--hold', hold), 1)
            post.assert_not_called()
            self.assertIn(f'{LOW}/team/db:9 is held, but is not in this send', self.err.getvalue())
            hold.write_text(f'{LOW}/team/app:1.0@sha256:abc\n')
            with mock.patch.object(mirror, 'notify') as post:
                self.assertEqual(self.cli('request', '--hold', hold), 1)
            post.assert_not_called()
            self.assertIn("hold 'sha256:abc' is not a whole sha256: digest", self.err.getvalue())

    def report_fixture(self):
        sbom = self.root / 'sbom'
        sbom.mkdir()
        held, passed, chart, unread = (f'{LOW}/team/{n}:1@sha256:{c * 64}'
                                       for n, c in (('app', 'a'), ('db', 'b'), ('chart', 'c'), ('broken', 'd')))
        listing = self.root / 'scan.txt'
        listing.write_text(f'{held}\n{passed}\n{chart}\n{unread}\n')

        def match(severity, state='fixed'):
            return {'vulnerability': {'id': f'CVE-{severity}-{state}', 'severity': severity,
                                      'fix': {'state': state, 'versions': ['1.4'] if state == 'fixed' else []}},
                    'artifact': {'name': 'zlib', 'version': '1.3'}}
        (sbom / f'sha256-{"a" * 64}.grype.json').write_text(json.dumps({'matches': [match('Critical'), match('High'), match('Critical', 'not-fixed')]}))
        (sbom / f'sha256-{"b" * 64}.grype.json').write_text(json.dumps({'matches': [match('Medium'), match('High', 'wont-fix')]}))
        (sbom / 'blocked.txt').write_text(held + '\n')
        (sbom / 'missing.txt').write_text(unread + '\n')
        return listing, sbom, held, passed, chart, unread

    def test_report_tables_each_scanned_image_and_says_why_a_held_one_is_held(self):
        listing, sbom, held, passed, chart, unread = self.report_fixture()
        with mock.patch.dict(os.environ, {'MIRROR_VULN_GATE': 'true'}):
            self.assertEqual(self.cli('report', listing, '--sbom-dir', sbom), 0)
        text = self.out.getvalue()
        self.assertIn('## Scan: 2 of 4 image(s) can be sent, 2 held (1 for findings, 1 not scanned)', text)
        self.assertIn(f'| `{held}` | 2 | 1 | 0 | 0 | held |', text)
        self.assertIn(f'| `{passed}` | 0 | 1 | 1 | 0 | passed |', text)
        self.assertIn(f'| `{chart}` | 0 | 0 | 0 | 0 | not scanned (no packages) |', text)
        self.assertIn(f'| `{unread}` | 0 | 0 | 0 | 0 | held: no SBOM |', text)
        self.assertIn(f'- `{held}`: CVE-Critical-fixed in zlib 1.3, fixed in 1.4', text)
        self.assertNotIn('CVE-High-fixed in', text, 'only findings at GRYPE_FAIL_ON or worse explain a hold')
        self.assertIn(f'- `{held}`: CVE-Critical-not-fixed in zlib 1.3, no fix', text, 'a finding with no fix holds too')

    def test_report_writes_a_junit_test_per_image_failed_when_held(self):
        listing, sbom, held, passed, chart, unread = self.report_fixture()
        junit = self.root / 'scan-junit.xml'
        with mock.patch.dict(os.environ, {'MIRROR_VULN_GATE': 'true'}):
            self.assertEqual(self.cli('report', listing, '--sbom-dir', sbom, '--junit', junit), 0)
        suite = ElementTree.parse(junit).getroot().find('testsuite')
        self.assertEqual((suite.get('name'), suite.get('tests'), suite.get('failures')), ('image scan (gate at Critical)', '4', '2'))
        cases = {case.get('classname'): case for case in suite.iter('testcase')}
        self.assertEqual(cases['team/app'].get('name'), '1: 2 critical, 1 high, 0 medium, 0 low')
        failure = cases['team/app'].find('failure')
        self.assertEqual(failure.get('message'), 'held: CVE-Critical-fixed in zlib 1.3, fixed in 1.4')
        self.assertIn('CVE-Critical-not-fixed in zlib 1.3, no fix', failure.text)
        self.assertNotIn('CVE-High', failure.text, 'only findings at GRYPE_FAIL_ON or worse explain a hold')
        self.assertEqual(cases['team/broken'].find('failure').get('message'), 'held: no SBOM: Syft could not read the image')
        for name in ('team/db', 'team/chart'):
            self.assertIsNone(cases[name].find('failure'), name)
        bad = {'vulnerability': {'id': 'CVE-\x1b', 'severity': 'Critical'}, 'artifact': {'name': 'z\x01', 'version': '1'}}
        (sbom / f'sha256-{"a" * 64}.grype.json').write_text(json.dumps({'matches': [bad]}))
        with mock.patch.dict(os.environ, {'MIRROR_VULN_GATE': ''}):
            self.assertEqual(self.cli('report', listing, '--sbom-dir', sbom, '--junit', junit), 0)
        failure = ElementTree.parse(junit).getroot().find('testsuite/testcase/failure')
        self.assertEqual(failure.get('message'), 'sent, the gate would hold it: CVE-? in z? 1, no fix',
                         'a control character from a package name would make the file unreadable')
        self.assertIn('(MIRROR_VULN_GATE is off: sent)', failure.text, 'a flagged image fails too, so it never looks clean')
        (sbom / f'sha256-{"a" * 64}.grype.json').unlink()  # Grype failed before writing its report
        with mock.patch.dict(os.environ, {'MIRROR_VULN_GATE': 'true'}):
            self.assertEqual(self.cli('report', listing, '--sbom-dir', sbom, '--junit', junit), 0)
        failure = ElementTree.parse(junit).getroot().find('testsuite/testcase/failure')
        self.assertEqual(failure.get('message'), "held: the scan blocked it without a finding to list: see the scan job's log",
                         'a held image never shows as a passing test')

    def test_report_ranks_the_highest_risk_findings_known_exploited_first(self):
        listing, sbom, held, passed, *_ = self.report_fixture()

        def match(cve, risk, package, exploited=None):
            return {'vulnerability': {'id': cve, 'severity': 'High', 'risk': risk, 'knownExploited': exploited,
                                      'fix': {'state': 'fixed', 'versions': ['3.1']}},
                    'artifact': {'name': package, 'version': '3.0'}}
        (sbom / f'sha256-{"a" * 64}.grype.json').write_text(json.dumps({'matches': [
            match('CVE-1', 55.9, 'libssl3'), match('CVE-1', 55.9, 'libcrypto3'), match('CVE-2', 9.9, 'zlib')]}))
        (sbom / f'sha256-{"b" * 64}.grype.json').write_text(json.dumps({'matches': [
            match('CVE-3', 2, 'curl', exploited=[{'cve': 'CVE-3'}])]}))
        with mock.patch.object(mirror, 'RISK_ROWS', 1):
            self.assertEqual(self.cli('report', listing, '--sbom-dir', sbom), 0)
        text = self.out.getvalue()
        self.assertIn('### Highest risk: 2 finding(s) at risk 10 or more, or known exploited', text)
        self.assertIn(f'| 2 | yes | `{passed.rpartition("@")[0]}` | CVE-3 | High | curl 3.0 | 3.1 |', text,
                      'a known exploit ranks first, whatever its risk')
        self.assertNotIn('| CVE-1 |', text, 'only RISK_ROWS rows')
        self.assertIn('1 more not shown', text)
        self.assertNotIn('CVE-2 |', text, 'below RISK_SHOWN and not known exploited')
        self.out.truncate(0)
        self.out.seek(0)
        self.assertEqual(self.cli('report', listing, '--sbom-dir', sbom), 0)
        self.assertIn(f'| 56 |  | `{held.rpartition("@")[0]}` | CVE-1 | High | libcrypto3 3.0, libssl3 3.0 | 3.1 |',
                      self.out.getvalue(), 'one row per image and vulnerability')

    def test_report_names_a_scan_report_a_stopped_scan_left_empty(self):
        listing, sbom, *_ = self.report_fixture()
        (sbom / f'sha256-{"b" * 64}.grype.json').write_text('')
        self.assertEqual(self.cli('report', listing, '--sbom-dir', sbom), 1)
        self.assertIn(f'sha256-{"b" * 64}.grype.json is empty or broken', self.err.getvalue())

    def test_report_holds_nothing_with_the_gate_off(self):
        listing, sbom, held, passed, _, unread = self.report_fixture()
        with mock.patch.dict(os.environ, {'MIRROR_VULN_GATE': ''}):
            self.assertEqual(self.cli('report', listing, '--sbom-dir', sbom), 0)
        text = self.out.getvalue()
        self.assertIn('## Scan: 4 image(s) scanned, all sent: MIRROR_VULN_GATE is off. The gate would hold 2 '
                      '(1 for findings, 1 not scanned)', text)
        self.assertIn(f'| `{held}` | 2 | 1 | 0 | 0 | sent, the gate would hold it |', text)
        self.assertIn(f'| `{passed}` | 0 | 1 | 1 | 0 | passed |', text)
        self.assertIn(f'| `{unread}` | 0 | 0 | 0 | 0 | sent, the gate would hold it: no SBOM |', text)
        self.assertIn(f'- `{held}`: CVE-Critical-not-fixed in zlib 1.3, no fix', text)
        self.assertIn('### Why each flagged image is flagged', text)

    def test_report_explains_a_negligible_gate_with_every_finding(self):
        listing, sbom, held, *_ = self.report_fixture()
        with mock.patch.dict(os.environ, {'MIRROR_VULN_GATE': 'true', 'GRYPE_FAIL_ON': 'negligible'}):
            self.assertEqual(self.cli('report', listing, '--sbom-dir', sbom), 0)
        self.assertIn(f'- `{held}`: CVE-High-fixed in zlib 1.3, fixed in 1.4', self.out.getvalue())

    def test_export_from_source_reads_upstream_at_the_pin_and_lands_at_the_target(self):
        with Registry(self) as registry:
            app, db = self.two_images(registry)
            registry.tags['docker.io/team/db:2'] = db  # a source named without its digest is read at its tag
            with mock.patch.dict(os.environ, {'MIRROR_REGISTRY': ''}):
                tar = self.root / 'all.tar'
                self.assertEqual(self.cli('export', '--from-source', '--all', '-o', tar), 0)
                self.assertEqual(self.tar_images(tar), [('docker.io/team/app:1.0', 'team/app', '1.0'),
                                                        ('docker.io/team/db:2', 'team/db', '2')])
                line = self.root / 'line.txt'
                line.write_text(f'docker.io/team/app:1.0@{app} org-dev/team/app\n')
                self.assertEqual(self.cli('export', '--from-source', '-T', line, 'docker.io/team/db:2',
                                          '-o', self.root / 'some.tar'), 0)
                self.assertEqual(self.tar_images(self.root / 'some.tar'),
                                 [('docker.io/team/db:2', 'team/db', '2'),
                                  ('docker.io/team/app:1.0', 'org-dev/team/app', '1.0')])
                self.assertEqual(self.cli('export', '--from-source', 'team/app:1.0', '-o', self.root / 'bad.tar'), 1)
                self.assertIn('--from-source takes', self.err.getvalue())

    def test_max_size_splits_whole_images_into_several_tars_and_none_means_one(self):
        with Registry(self) as registry, mock.patch.object(mirror, 'image_bytes', side_effect=[3, 3, 9]):
            for name in ('a', 'b', 'c'):
                registry.tags[f'{LOW}/team/{name}:1'] = registry.image(name)
            self.assertEqual(self.cli('export', 'team/a:1', 'team/b:1', 'team/c:1', '-o', self.root / 'carry.tar',
                                      '--max-size', '6'), 0)
            self.assertEqual(sorted(p.name for p in self.root.glob('carry-*.tar')),
                             ['carry-001-of-002.tar', 'carry-002-of-002.tar'])
            self.assertEqual(len(self.tar_images(self.root / 'carry-001-of-002.tar')), 2)
            self.assertIn('over --max-size', self.err.getvalue())
            self.assertEqual(self.cli('export', 'team/a:1', 'team/b:1', 'team/c:1', '-o', self.root / 'whole.tar'), 0)
            self.assertEqual(len(self.tar_images(self.root / 'whole.tar')), 3)
        self.assertEqual(mirror.size('4GiB'), 4 * 1024 ** 3)
        self.assertEqual(mirror.size('4GB'), 4 * 10 ** 9)

    def test_staging_is_beside_the_tar_or_overridden_and_always_removed(self):
        staging = self.root / 'big-disk'
        with Registry(self) as registry:
            registry.tags[f'{LOW}/team/app:1.0'] = registry.image('app')
            with mock.patch.object(mirror, 'copy', side_effect=mirror.MirrorError('registry down')):
                self.assertEqual(self.cli('export', 'team/app:1.0', '-o', self.root / 'out' / 'x.tar',
                                          '--staging-dir', staging), 1)
            self.assertEqual(list(staging.iterdir()), [])
            self.assertEqual(list((self.root / 'out').iterdir()), [])
            seen = []
            real = registry.copy

            def watch(source, destination, *sides):
                seen.append((Path(destination[4:]).parent.parent.parent, os.environ['TMPDIR']))
                real(source, destination, *sides)
            with mock.patch.object(mirror, 'copy', side_effect=watch):
                self.assertEqual(self.cli('export', 'team/app:1.0', '-o', self.root / 'out' / 'x.tar'), 0)
            self.assertEqual(seen[0][0], self.root / 'out')
            self.assertTrue(seen[0][1].startswith(str(self.root / 'out' / '.mirror-staging-')))
            self.assertEqual(sorted(p.name for p in (self.root / 'out').iterdir()), ['x.tar', 'x.tar.sha256'])
        self.assertNotIn('TMPDIR', os.environ)
        with Registry(self) as registry, mock.patch.dict(os.environ, {'MIRROR_STAGING_DIR': str(staging / 'work')}):
            self.two_images(registry)
            self.assertEqual(self.cli('sync'), 0)
            self.assertEqual(os.environ['TMPDIR'], str((staging / 'work').resolve()),
                             'MIRROR_STAGING_DIR moves every command off the system /tmp, sync included')

    def test_import_pushes_digests_unchanged_skips_present_and_moves_a_tag_unless_no_clobber(self):
        with Registry(self) as registry:
            tar, digest = self.exported(registry)
            os.environ['MIRROR_REGISTRY'] = 'high.example.internal'
            self.assertEqual(self.cli('import', tar, '--rewrite-base-path', 'org-dev'), 0)
            self.assertEqual(registry.tags['high.example.internal/org-dev/app:1.0'], digest)
            self.assertTrue(tar.exists())  # a named tar is kept
            with mock.patch.object(mirror, 'copy') as push:
                self.assertEqual(self.cli('import', tar, '--rewrite-base-path', 'org-dev'), 0)
            push.assert_not_called()
            registry.tags['high.example.internal/team/app:1.0'] = 'sha256:' + 'b' * 64
            self.assertEqual(self.cli('import', tar, '--no-clobber'), 1)
            self.assertEqual(registry.tags['high.example.internal/team/app:1.0'], 'sha256:' + 'b' * 64)
            self.assertEqual(self.cli('import', tar), 0)
            self.assertEqual(registry.tags['high.example.internal/team/app:1.0'], digest)
        with mock.patch.object(mirror, 'raw_digest', side_effect=mirror.MirrorError('skopeo inspect failed: unauthorized')), \
                mock.patch.object(mirror, 'copy') as push:
            self.assertEqual(self.cli('import', tar), 1)  # not read as an absent tag
        push.assert_not_called()

    def test_import_refuses_a_tar_without_a_matching_checksum(self):
        tar = self.root / 'carry.tar'
        tar.write_bytes(b'not the exported bytes')
        with self.assertRaisesRegex(mirror.MirrorError, 'sha256 is missing'):
            mirror.import_tar(tar)
        tar.with_name('carry.tar.sha256').write_text('0' * 64 + '  carry.tar\n')
        with self.assertRaisesRegex(mirror.MirrorError, 'does not match'):
            mirror.import_tar(tar)

    def test_a_directory_is_an_inbox_and_imported_tars_leave_it(self):
        inbox = self.root / 'received'
        inbox.mkdir()
        with Registry(self) as registry:
            tar, digest = self.exported(registry)
            half, _ = self.exported(registry, 'half.tar', f'{LOW}/team/db:2')
            for path in (tar, tar.with_name('carry.tar.sha256'), half):
                os.replace(path, inbox / path.name)
            os.environ['MIRROR_REGISTRY'] = 'high.example.internal'
            self.assertEqual(self.cli('import', inbox, '--keep'), 0)
            self.assertTrue((inbox / 'carry.tar').exists())
            self.assertEqual(self.cli('import', inbox), 0)
            self.assertEqual(sorted(p.name for p in inbox.iterdir()), ['half.tar'])  # no .sha256 yet: waits
            self.assertIn('waiting for half.tar.sha256', self.err.getvalue())
            self.assertEqual(registry.tags['high.example.internal/team/app:1.0'], digest)

    def test_strip_components_removes_the_first_segment_on_export_or_import(self):
        self.assertEqual(mirror.rebase('team/prom/prometheus', 1), 'prom/prometheus')
        self.assertEqual(mirror.rebase('team/app', 1), 'app')
        self.assertEqual(mirror.rebase('team/app', 'new-org'), 'new-org/app')
        self.assertEqual(mirror.rebase('team/app', ''), 'team/app')
        with Registry(self) as registry:
            tar, digest = self.exported(registry)
            os.environ['MIRROR_REGISTRY'] = 'high.example.internal'
            self.assertEqual(self.cli('import', tar, '--strip-components', '1'), 0)
            self.assertEqual(registry.tags['high.example.internal/app:1.0'], digest)
            os.environ['MIRROR_REWRITE_BASE_PATH'] = 'org'
            with self.assertRaises(SystemExit):  # both at once is refused
                self.cli('import', tar, '--strip-components', '1')

    def test_import_no_checksum_takes_a_tar_without_its_sha256_but_still_checks_one_that_is_there(self):
        with Registry(self) as registry:
            tar, digest = self.exported(registry)
            sidecar = tar.with_name('carry.tar.sha256')
            good = sidecar.read_text()
            sidecar.unlink()
            os.environ['MIRROR_REGISTRY'] = 'high.example.internal'
            self.assertEqual(self.cli('import', tar), 1)
            inbox = self.root / 'inbox'
            inbox.mkdir()
            shutil.copyfile(tar, inbox / 'carry.tar')
            self.assertEqual(self.cli('import', inbox), 0)  # waits for the .sha256
            self.assertEqual(list(inbox.iterdir()), [inbox / 'carry.tar'])
            self.assertEqual(self.cli('import', inbox, '--no-checksum'), 0)
            self.assertEqual(registry.tags['high.example.internal/team/app:1.0'], digest)
            self.assertEqual(list(inbox.iterdir()), [])
            self.assertEqual(self.cli('import', tar, '--no-checksum'), 0)
            sidecar.write_text('0' * 64 + '  carry.tar\n')
            self.assertEqual(self.cli('import', tar, '--no-checksum'), 1)  # present and wrong: refused
            sidecar.write_text(good)

    def s3_env(self):
        os.environ.update({'MIRROR_S3_ENDPOINT': 'https://s3.example.internal:9000', 'AWS_ACCESS_KEY_ID': 'AKID',
                           'AWS_SECRET_ACCESS_KEY': 'secret', 'MIRROR_S3_PREFIX': 'mirror'})

    # Catalog, add, platforms and promote

    def test_catalog_requires_a_digest_and_an_org_and_repository(self):
        pinned = 'docker.io/library/alpine:3.20@sha256:' + 'a'*64
        self.assertEqual(mirror.parse_image(pinned, 'team-dev/library/alpine')['target'], 'team-dev/library/alpine')
        for source, target in [('docker.io/library/alpine:3.20', 'mirror/alpine'),
                               (pinned, 'alpine'), (pinned, 'mirror/../alpine'), (pinned, 'mirror//alpine'),
                               ('docker.io/../alpine:3.20@sha256:' + 'a'*64, 'mirror/alpine')]:
            with self.subTest(source=source, target=target), self.assertRaises(mirror.MirrorError):
                mirror.parse_image(source, target)

    def test_duplicate_targets_fail(self):
        path = self.root / 'images.txt'
        path.write_text(('docker.io/library/alpine:3.20@sha256:' + 'a'*64 + ' mirror/alpine\n') * 2)
        with self.assertRaisesRegex(mirror.MirrorError, 'duplicate'):
            mirror.catalog(path)

    def test_catalog_names_every_bad_line(self):
        path = self.root / 'images.txt'
        good = 'docker.io/library/alpine:3.20@sha256:' + 'a'*64
        path.write_text(f'# header\n{good} mirror/alpine\ndocker.io/prom/prometheus:v3@sha256:abc itis-dev/prom/prometheus\n'
                        f'{good} alpine\njust-one-field\n')
        with self.assertRaises(mirror.MirrorError) as caught:
            mirror.catalog(path)
        said = str(caught.exception)
        self.assertIn('has 3 invalid line(s)', said)
        self.assertIn('images.txt line 3: digest sha256:abc is not sha256: followed by 64 lowercase hex', said)
        self.assertIn('    docker.io/prom/prometheus:v3@sha256:abc itis-dev/prom/prometheus', said)
        self.assertIn('images.txt line 4: target alpine is not <org>/<repository>', said)
        self.assertIn('images.txt line 5: expected 2 fields (source and target), found 1', said)
        self.assertIn(f'{mirror.prog()} add <registry>/<repository>:<tag>', said)
        self.assertNotIn('line 2', said)

    def test_catalog_skips_comments_including_after_a_byte_order_mark(self):
        path = self.root / 'images.txt'
        good = 'docker.io/library/alpine:3.20@sha256:' + 'a'*64 + ' mirror/alpine'
        path.write_bytes(('\ufeff# saved by Notepad\r\n   # indented\r\n\t# tab\r\n' + good + '  # note\r\n').encode())
        self.assertEqual([i['target'] for i in mirror.catalog(path)], ['mirror/alpine'])
        mirror.write_catalog(path, ['docker.io/library/busybox:1@sha256:' + 'b'*64 + ' mirror/busybox'])
        self.assertEqual(len(mirror.catalog(path)), 2)

    def test_a_line_with_no_digest_waits_for_renovate_and_add_replaces_it(self):
        path = self.root / 'images.txt'
        good = 'docker.io/library/alpine:3.20@sha256:' + 'a'*64 + ' mirror/alpine'
        path.write_text(f'{good}\n# from the wiki\ndocker.io/prom/prometheus:v3.13.4 team-dev/prom/prometheus\n'
                        'docker.io/prom/prometheus:v3.13.4 other/prometheus\n')
        with mock.patch('sys.stderr', new=io.StringIO()) as err:
            self.assertEqual([i['target'] for i in mirror.catalog(path)], ['mirror/alpine'])
        self.assertIn("images.txt line 3: docker.io/prom/prometheus:v3.13.4 has no digest yet, skipped until Renovate's",
                      err.getvalue())
        unpinned = []
        mirror.catalog(path, unpinned)
        self.assertEqual(unpinned, ['docker.io/prom/prometheus:v3.13.4'] * 2)
        image = json.dumps({'schemaVersion': 2, 'config': {'mediaType': 'application/vnd.oci.image.config.v1+json'},
                            'layers': []}).encode()
        pinned = 'sha256:' + hashlib.sha256(image).hexdigest()
        with mock.patch.object(mirror, 'run', side_effect=[image]):
            mirror.add_image(path, 'docker.io/prom/prometheus:v3.13.4', 'team-dev/prom/prometheus')
        self.assertEqual(path.read_text().splitlines(), [
            good, 'docker.io/prom/prometheus:v3.13.4 other/prometheus',
            f'docker.io/prom/prometheus:v3.13.4@{pinned} team-dev/prom/prometheus'])

    def test_add_reports_a_bad_catalog_line_before_any_lookup(self):
        path = self.root / 'images.txt'
        path.write_text('docker.io/prom/prometheus:v3@sha256:abc itis-dev/prom/prometheus\n')
        with mock.patch.object(mirror, 'run') as lookup, \
                self.assertRaisesRegex(mirror.MirrorError, 'images.txt line 1: digest sha256:abc is not'):
            mirror.add_image(path, 'docker.io/prom/prometheus:v3', 'itis-dev/prom/prometheus')
        lookup.assert_not_called()

    def test_add_resolves_a_pin(self):
        path = self.root / 'images.txt'
        image = json.dumps({'schemaVersion': 2, 'config': {'mediaType': 'application/vnd.oci.image.config.v1+json'},
                            'layers': []}).encode()
        index = json.dumps({'schemaVersion': 2, 'manifests': [
            {'digest': 'sha256:' + hashlib.sha256(image).hexdigest(),
             'platform': {'os': 'linux', 'architecture': 'amd64'}}]}).encode()
        pinned = 'sha256:' + hashlib.sha256(index).hexdigest()
        with mock.patch.object(mirror, 'run', side_effect=[index, image]) as lookup:
            mirror.add_image(path, 'docker.io/prom/prometheus:v3.13.4', 'team-dev/prom/prometheus')
        self.assertEqual(lookup.call_args_list[0].args[-1], 'docker://docker.io/prom/prometheus:v3.13.4')
        self.assertEqual(path.read_text(), f'docker.io/prom/prometheus:v3.13.4@{pinned} team-dev/prom/prometheus\n')
        self.assertEqual(mirror.normalise('alpine:3.20'), 'docker.io/library/alpine:3.20')
        for short, full in [('prom/prometheus:v3.13.4', 'docker.io/prom/prometheus:v3.13.4'),
                            ('alpine:3.20', 'docker.io/library/alpine:3.20')]:
            with self.assertRaisesRegex(mirror.MirrorError, f'no registry host; give the full reference, for example {full}'):
                mirror.add_image(path, short, 'team-dev/prom/prometheus')
            with self.assertRaises(mirror.MirrorError):
                mirror.parse_image(short + '@sha256:' + 'a'*64, 'team-dev/prom/prometheus')
        self.assertEqual(mirror.parse_image('registry:5000/a/b:1@sha256:' + 'a'*64, 'team/b')['tag'], '1')
        self.assertEqual(mirror.normalise('quay.io/org/image:1'), 'quay.io/org/image:1')
        self.assertEqual(mirror.normalise('localhost:5000/image:1'), 'localhost:5000/image:1')

    def test_add_refuses_signatures_and_metadata_artifacts(self):
        image_config = {'mediaType': 'application/vnd.docker.container.image.v1+json'}
        self.assertTrue(mirror.runnable({'schemaVersion': 2, 'config': image_config, 'layers': []}))
        # cosign's .sig tag: an image config media type, an empty {} config and a simplesigning layer.
        cosign = {'schemaVersion': 2, 'mediaType': 'application/vnd.oci.image.manifest.v1+json',
                  'config': {'mediaType': 'application/vnd.oci.image.config.v1+json', 'size': 2,
                             'digest': 'sha256:44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a'},
                  'layers': [{'mediaType': 'application/vnd.dev.cosign.simplesigning.v1+json',
                              'digest': 'sha256:' + 'ab'*32, 'size': 251}]}
        for artifact in ({'schemaVersion': 2, 'manifests': [{'digest': 'sha256:' + 'b'*64,
                                                             'artifactType': 'application/vnd.cncf.notary.signature'}]},
                         {'schemaVersion': 2, 'artifactType': 'application/vnd.example.metadata.config.v1+json',
                          'config': {'mediaType': 'application/vnd.oci.empty.v1+json'}, 'layers': []},
                         {'schemaVersion': 2, 'config': {'mediaType': 'application/vnd.dev.cosign.simplesigning.v1+json'}},
                         cosign,
                         {'schemaVersion': 2, 'manifests': [{'digest': 'sha256:' + 'b'*64,
                          'mediaType': 'application/vnd.oci.image.manifest.v1+json',
                          'platform': {'os': 'unknown', 'architecture': 'unknown'}}]}):
            with self.subTest(artifact=artifact):
                self.assertFalse(mirror.runnable(artifact))
                with mock.patch.object(mirror, 'run', return_value=json.dumps(artifact).encode()), \
                        self.assertRaisesRegex(mirror.MirrorError, 'not a container image'):
                    mirror.add_image(self.root / 'images.txt', 'docker.io/bitnami/redis:sha256-' + 'c'*64 + '.sig',
                                     'mirror/bitnami/redis')
        self.assertFalse((self.root / 'images.txt').exists())

    def test_add_accepts_an_index_whose_children_omit_the_optional_platform(self):
        path = self.root / 'images.txt'
        image = {'schemaVersion': 2, 'config': {'mediaType': 'application/vnd.oci.image.config.v1+json'},
                 'layers': [{'mediaType': 'application/vnd.oci.image.layer.v1.tar+gzip'}]}
        child = json.dumps(image).encode()
        nested = json.dumps({'schemaVersion': 2, 'manifests': [{'digest': 'sha256:' + hashlib.sha256(child).hexdigest()}]})
        index = json.dumps({'schemaVersion': 2, 'manifests': [
            {'mediaType': 'application/vnd.oci.image.manifest.v1+json',
             'digest': 'sha256:' + hashlib.sha256(child).hexdigest(), 'size': len(child)}]})
        # A nested index says nothing about its children, so each is fetched and checked by digest.
        outer = json.dumps({'schemaVersion': 2, 'manifests': [{
            'mediaType': 'application/vnd.oci.image.index.v1+json',
            'digest': 'sha256:' + hashlib.sha256(nested.encode()).hexdigest()}]})
        for raws, tag in (([index.encode(), child], '1.0'), ([outer.encode(), nested.encode(), child], '2.0')):
            with self.subTest(tag=tag), mock.patch.object(mirror, 'run', side_effect=raws) as call:
                self.assertEqual(mirror.main(['--catalog', str(path), 'add', f'example.org/team/image:{tag}',
                                              'mirror/image']), 0)
            self.assertEqual(call.call_count, len(raws))
        self.assertEqual(len(mirror.catalog(path)), 2)
        with mock.patch.object(mirror, 'run', side_effect=[outer.encode(), b'{"tampered": true}']), \
                self.assertRaisesRegex(mirror.MirrorError, 'manifest digest mismatch'):
            mirror.add_image(path, 'example.org/team/image:3.0', 'mirror/image')

    def test_add_accepts_every_layer_type_skopeo_copies(self):
        path = self.root / 'images.txt'
        layers = ('application/vnd.docker.image.rootfs.diff.tar', 'application/vnd.docker.image.rootfs.diff.tar.gzip',
                  'application/vnd.docker.image.rootfs.foreign.diff.tar',
                  'application/vnd.docker.image.rootfs.foreign.diff.tar.gzip',
                  'application/vnd.oci.image.layer.v1.tar', 'application/vnd.oci.image.layer.v1.tar+zstd',
                  'application/vnd.oci.image.layer.nondistributable.v1.tar+gzip')
        for number, layer in enumerate(layers):
            manifest = json.dumps({'schemaVersion': 2, 'mediaType': mirror.MANIFESTS[1],
                                   'config': {'mediaType': 'application/vnd.docker.container.image.v1+json'},
                                   'layers': [{'mediaType': layer}]}).encode()
            with self.subTest(layer=layer), mock.patch.object(mirror, 'run', return_value=manifest):
                mirror.add_image(path, f'example.org/team/image:{number}', 'mirror/image')
        self.assertEqual(len(mirror.catalog(path)), len(layers))

    def test_add_checks_each_index_child_and_refuses_an_index_of_signatures(self):
        path = self.root / 'images.txt'
        image_config = {'mediaType': 'application/vnd.oci.image.config.v1+json', 'size': 2,
                        'digest': 'sha256:44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a'}
        # A cosign signature uses the image manifest media type, so its descriptor alone cannot tell.
        signature = json.dumps({'schemaVersion': 2, 'mediaType': mirror.MANIFESTS[0], 'config': image_config,
                                'layers': [{'mediaType': 'application/vnd.dev.cosign.simplesigning.v1+json'}]}).encode()
        image = json.dumps({'schemaVersion': 2, 'mediaType': mirror.MANIFESTS[0], 'config': image_config,
                            'layers': [{'mediaType': 'application/vnd.oci.image.layer.v1.tar+gzip'}]}).encode()
        manifests = {'sha256:' + hashlib.sha256(raw).hexdigest(): raw for raw in (signature, image)}

        def listing(*children):
            return json.dumps({'schemaVersion': 2, 'mediaType': mirror.INDEXES[0], 'manifests': [
                {'mediaType': mirror.MANIFESTS[0], 'digest': 'sha256:' + hashlib.sha256(raw).hexdigest(),
                 'size': len(raw)} for raw in children]}).encode()

        def registry(index):
            return lambda *args: manifests.get(args[-1].rsplit('@', 1)[-1], index)

        for index in (listing(signature), listing(signature, signature)):
            with self.subTest(index=index), mock.patch.object(mirror, 'run', side_effect=registry(index)), \
                    self.assertRaisesRegex(mirror.MirrorError, 'not a container image'):
                mirror.add_image(path, 'example.org/team/image:signatures', 'mirror/image')
        self.assertFalse(path.exists())
        with mock.patch.object(mirror, 'run', side_effect=registry(listing(signature, image))):
            mirror.add_image(path, 'example.org/team/image:1.0', 'mirror/image')
        self.assertEqual([i['tag'] for i in mirror.catalog(path)], ['1.0'])

    def test_skopeo_transport_omits_tag_but_keeps_port_and_digest(self):
        reference = 'registry.example.internal:5000/team/image:1.0@sha256:' + 'a'*64
        self.assertEqual(mirror.transport_reference(reference),
                         'registry.example.internal:5000/team/image@sha256:' + 'a'*64)


    # Provenance of a platform image

    def platform_index(self, registry):
        """An upstream amd64 and arm64 index pinned in images.txt; skopeo inspect --raw reads the fake registry."""
        amd, arm = registry.image('app amd64'), registry.image('app arm64')
        index = json.dumps({'schemaVersion': 2, 'mediaType': mirror.INDEXES[0], 'manifests': [
            {'mediaType': mirror.MANIFESTS[0], 'digest': amd, 'platform': {'os': 'linux', 'architecture': 'amd64'}},
            {'mediaType': mirror.MANIFESTS[0], 'digest': arm, 'platform': {'os': 'linux', 'architecture': 'arm64'}}]}).encode()
        pinned = 'sha256:' + hashlib.sha256(index).hexdigest()
        registry.manifests[pinned] = index
        self.catalog.write_text(f'docker.io/team/app:1.0@{pinned} team/app\n')
        os.environ['MIRROR_PLATFORM'] = 'linux/amd64'
        upstream = []

        def run(*args):
            upstream.append(args[-1])
            return registry.manifests[args[-1].rsplit('@', 1)[1]]
        return pinned, amd, arm, mock.patch.object(mirror, 'run', side_effect=run), upstream

    def test_sync_with_a_platform_pushes_provenance_that_request_export_import_and_verify_provenance_carry(self):
        with Registry(self) as registry:
            pinned, amd, arm, skopeo, upstream = self.platform_index(registry)
            proof = 'sha256-' + amd[7:] + '.prov'
            with skopeo:
                self.assertEqual(self.cli('sync'), 0)
            self.assertEqual(registry.tags[f'{LOW}/team/app:1.0'], amd)
            record = json.loads(self.ledger.read_text())['synced']['team/app:1.0']
            self.assertEqual(record['pin'], f'{pinned} linux/amd64', 'the ledger keeps the upstream index digest')
            self.assertEqual(record['provenance'], registry.tags[f'{LOW}/team/app:{proof}'])
            upstream.clear()
            with skopeo, mock.patch.object(mirror, 'copy') as again:
                self.assertEqual(self.cli('sync'), 0)
            again.assert_not_called()
            self.assertEqual(upstream, [], 'an unchanged image reads nothing upstream')
            # request carries the provenance with its image, by catalog or by name, and once sent only when it changes.
            os.environ['MIRROR_REQUEST_URL'] = 'https://nifi.example.internal/contentListener'
            for args in (['request', '--dry-run'], ['request', 'team/app:1.0', '--dry-run']):
                self.out.truncate(0)
                self.out.seek(0)
                self.assertEqual(self.cli(*args), 0)
                self.assertEqual(self.out.getvalue().splitlines(), [
                    f'would request: {LOW}/team/app:1.0@{amd}', f'would request: {LOW}/team/app:1.0-{amd[7:19]}@{amd}',
                    f'would request: {LOW}/team/app:{proof}@{record["provenance"]}'])
            ledger = json.loads(self.ledger.read_text())
            ledger['sent'] = {'team/app:1.0': {'digest': amd}, f'team/app:1.0-{amd[7:19]}': {'digest': amd}}  # before provenance
            self.ledger.write_text(json.dumps(ledger))
            self.assertEqual(mirror.wanted_images(self.catalog, self.ledger, (), None, False), [(LOW, 'team/app', proof)])
            # export and import carry it; import checks it before the first push.
            tar = self.root / 'carry.tar'
            self.assertEqual(self.cli('export', '--all', '-o', tar), 0)
            self.assertEqual([i[2] for i in self.tar_images(tar)], ['1.0', f'1.0-{amd[7:19]}', proof])
            os.environ['MIRROR_REGISTRY'] = 'high.example.internal'
            self.assertEqual(self.cli('import', tar), 0)
            self.assertEqual(registry.tags['high.example.internal/team/app:' + proof], record['provenance'])
            # verify-provenance reads only the high registry: the image is the amd64 child of the pinned index.
            upstream.clear()
            self.assertEqual(self.cli('verify-provenance'), 0)
            self.assertEqual(self.cli('verify-provenance', 'team/app:1.0'), 0)
            self.assertIn(f'is the linux/amd64 image of docker.io/team/app:1.0@{pinned}', self.err.getvalue())
            self.assertEqual(upstream, [])
            registry.tags['high.example.internal/team/app:1.0'] = arm  # a tag moved to an image with no provenance
            self.assertEqual(self.cli('verify-provenance', 'team/app:1.0'), 1)
            self.assertIn(f'no provenance image team/app:sha256-{arm[7:]}.prov', self.err.getvalue())
            registry.tags['high.example.internal/team/app:1.0'] = amd
            self.catalog.write_text(f'docker.io/team/app:1.0@sha256:{"e" * 64} team/app\n')  # images.txt pins another index
            self.assertEqual(self.cli('verify-provenance'), 1)
            self.assertIn('but images.txt pins sha256:' + 'e' * 64, self.err.getvalue())
            registry.tags['high.example.internal/team/app:1.0'] = 'sha256:' + 'e' * 64  # crossed whole
            self.assertEqual(self.cli('verify-provenance'), 0)

    def test_provenance_proves_only_the_platform_image_of_the_index_it_hashes_to(self):
        amd, arm = 'sha256:' + 'b' * 64, 'sha256:' + 'c' * 64
        index = json.dumps({'schemaVersion': 2, 'manifests': [
            {'digest': amd, 'platform': {'os': 'linux', 'architecture': 'amd64'}},
            {'digest': arm, 'platform': {'os': 'linux', 'architecture': 'arm64'}}]}).encode()
        pinned = 'sha256:' + hashlib.sha256(index).hexdigest()
        source = f'docker.io/team/app:1.0@{pinned}'

        def directory(index=index, source=source, digest=amd, platform='linux/amd64'):
            """A provenance image as skopeo copies it to dir:"""
            layout, root = mirror.provenance_layout(index, source, digest, platform)
            copied = Path(tempfile.mkdtemp(dir=self.root))
            for item in (layout / 'blobs/sha256').iterdir():
                shutil.copyfile(item, copied / ('manifest.json' if 'sha256:' + item.name == root else item.name))
            return copied, root

        good, root = directory()
        self.assertEqual(mirror.check_provenance(good, amd)['source'], source)
        self.assertEqual(directory()[1], root, 'the same index and image always give the same provenance digest')
        manifest = json.loads((good / 'manifest.json').read_text())
        config = json.loads((good / manifest['config']['digest'][7:]).read_text())
        # An ordinary amd64 image: NiFi Platform Selection linux/amd64 and every registry take it.
        self.assertEqual((config['os'], config['architecture']), ('linux', 'amd64'))
        self.assertTrue(mirror.runnable(manifest))
        for case, (copied, _), digest, error in (
                ('another image', (good, root), arm, 'names sha256:b+, not sha256:c'),
                ('index edited', directory(index=index.replace(b'amd64', b'AMD64')), amd, 'does not hash to'),
                ('wrong platform', directory(digest=arm), arm, 'lists no linux/amd64 image'),
                ('not listed', directory(digest='sha256:' + 'd' * 64), 'sha256:' + 'd' * 64, 'lists no linux/amd64 image')):
            with self.subTest(case), self.assertRaisesRegex(mirror.MirrorError, error):
                mirror.check_provenance(copied, digest)
        layer = good / manifest['layers'][0]['digest'][7:]
        layer.write_bytes(b'x' + layer.read_bytes()[1:])
        with self.assertRaisesRegex(mirror.MirrorError, 'matching its digest'):
            mirror.check_provenance(good, amd)

    def test_import_refuses_a_tar_whose_provenance_does_not_prove_its_image(self):
        with Registry(self) as registry:
            pinned, amd, arm, skopeo, _ = self.platform_index(registry)
            with skopeo:
                self.assertEqual(self.cli('sync'), 0)
            proof = 'sha256-' + amd[7:] + '.prov'
            registry.tags[f'{LOW}/team/app:sha256-{arm[7:]}.prov'] = registry.tags[f'{LOW}/team/app:{proof}']
            tar = self.root / 'forged.tar'
            self.assertEqual(self.cli('export', f'team/app:sha256-{arm[7:]}.prov', '-o', tar), 0)
            os.environ['MIRROR_REGISTRY'] = 'high.example.internal'
            self.assertEqual(self.cli('import', tar), 1)
            self.assertIn(f'names {amd}, not {arm}', self.err.getvalue())
            self.assertFalse([t for t in registry.tags if t.startswith('high.')], 'a refusal pushes nothing')

    def test_platform_selection_picks_one_child_or_fails(self):
        child = {'digest': 'sha256:' + 'b'*64, 'platform': {'os': 'linux', 'architecture': 'amd64'}}
        arm = {'digest': 'sha256:' + 'c'*64, 'platform': {'os': 'linux', 'architecture': 'arm', 'variant': 'v7'}}
        attestation = {'digest': 'sha256:' + 'd'*64, 'platform': {'os': 'unknown', 'architecture': 'unknown'}}
        listing = json.dumps({'schemaVersion': 2, 'manifests': [child, arm, attestation]}).encode()
        pinned = 'sha256:' + 'a'*64
        with mock.patch.object(mirror, 'run', return_value=listing):
            self.assertEqual(mirror.platform_digest('docker://low/x@' + pinned, pinned, 'MIRROR_SOURCE_REGISTRY'), pinned)
            for wanted, expected in (('linux/amd64', child['digest']), ('linux/arm/v7', arm['digest'])):
                with mock.patch.dict(os.environ, {'MIRROR_PLATFORM': wanted}):
                    self.assertEqual(mirror.platform_digest('docker://low/x@' + pinned, pinned, 'MIRROR_SOURCE_REGISTRY'), expected)
            with mock.patch.dict(os.environ, {'MIRROR_PLATFORM': 'linux/s390x'}), \
                    self.assertRaisesRegex(mirror.MirrorError, 'found 0'):
                mirror.platform_digest('docker://low/x@' + pinned, pinned, 'MIRROR_SOURCE_REGISTRY')
        single = b'{"schemaVersion":2,"config":{},"layers":[]}'
        with mock.patch.object(mirror, 'run', side_effect=[single, b'{"os": "linux", "architecture": "amd64"}']), \
                mock.patch.dict(os.environ, {'MIRROR_PLATFORM': 'linux/amd64'}):
            self.assertEqual(mirror.platform_digest('docker://low/x@' + pinned, pinned, 'MIRROR_SOURCE_REGISTRY'), pinned)
        # A single image is checked against its config: the wrong architecture or variant fails.
        for wanted, config in (('linux/amd64', {'os': 'linux', 'architecture': 'arm64'}),
                               ('linux/arm/v7', {'os': 'linux', 'architecture': 'arm', 'variant': 'v6'}),
                               ('linux/amd64', [])):
            with self.subTest(wanted=wanted, config=config), \
                    mock.patch.object(mirror, 'run', side_effect=[single, json.dumps(config).encode()]) as call, \
                    mock.patch.dict(os.environ, {'MIRROR_PLATFORM': wanted}), \
                    self.assertRaisesRegex(mirror.MirrorError, 'image, not ' + wanted):
                mirror.platform_digest('docker://low/x@' + pinned, pinned, 'MIRROR_SOURCE_REGISTRY')
            self.assertIn('--config', call.call_args.args)

    def test_image_config_artifact_type_is_still_an_image(self):
        # Chainguard's index (docker.io/chainguard/python) marks each platform image this way.
        amd, arm, pinned = 'sha256:' + 'b'*64, 'sha256:' + 'c'*64, 'sha256:' + 'a'*64
        config_type = 'application/vnd.oci.image.config.v1+json'
        index = {'schemaVersion': 2, 'mediaType': mirror.INDEXES[0], 'manifests': [
            {'mediaType': mirror.MANIFESTS[0], 'digest': amd, 'artifactType': config_type,
             'platform': {'os': 'linux', 'architecture': 'amd64'}},
            {'mediaType': mirror.MANIFESTS[0], 'digest': arm, 'artifactType': config_type,
             'platform': {'os': 'linux', 'architecture': 'arm64'}}]}
        image = {'schemaVersion': 2, 'mediaType': mirror.MANIFESTS[0], 'config': {'mediaType': config_type},
                 'layers': [{'mediaType': 'application/vnd.oci.image.layer.v1.tar+gzip'}]}
        self.assertTrue(mirror.runnable(index, lambda digest: json.dumps(image).encode()))
        self.assertTrue(mirror.runnable({**image, 'artifactType': config_type}))
        with mock.patch.dict(os.environ, {'MIRROR_PLATFORM': 'linux/amd64'}), \
                mock.patch.object(mirror, 'run', return_value=json.dumps(index).encode()):
            self.assertEqual(mirror.platform_digest('docker://up/x@' + pinned, pinned, 'MIRROR_SOURCE_REGISTRY'), amd)

    def test_index_without_platforms_is_selected_by_each_child_config(self):
        amd, arm = 'sha256:' + 'b'*64, 'sha256:' + 'c'*64
        configs = {amd: {'os': 'linux', 'architecture': 'amd64'}, arm: {'os': 'linux', 'architecture': 'arm64'}}
        signature = {'digest': 'sha256:' + 'd'*64, 'artifactType': 'application/vnd.dev.cosign.artifact.sig.v1+json'}
        pinned = 'sha256:' + 'a'*64

        def registry(children):
            listing = json.dumps({'schemaVersion': 2, 'manifests': children}).encode()

            def fake_run(*args):
                if '--config' not in args:
                    return listing
                return json.dumps(configs[args[-1].rsplit('@', 1)[1]]).encode()
            return fake_run

        with mock.patch.dict(os.environ, {'MIRROR_PLATFORM': 'linux/amd64'}):
            # An index child's platform is optional; the child's own config names it instead.
            for children, expected in (([{'digest': arm}, {'digest': amd}, signature], amd),
                                       ([{'digest': arm}, {'digest': amd, 'platform': configs[amd]}], amd)):
                with self.subTest(children=children), mock.patch.object(mirror, 'run', side_effect=registry(children)):
                    self.assertEqual(mirror.platform_digest('docker://up/x@' + pinned, pinned, 'MIRROR_SOURCE_REGISTRY'), expected)
            # Never the whole index: an arm64-only index fails, and so does a nested index nobody can select from.
            for children, found in (([{'digest': arm}], 0), ([{'digest': amd}, {'digest': amd}], 2),
                                    ([{'digest': amd, 'mediaType': mirror.INDEXES[0]}], 0)):
                with self.subTest(children=children), mock.patch.object(mirror, 'run', side_effect=registry(children)), \
                        self.assertRaisesRegex(mirror.MirrorError, f'found {found}'):
                    mirror.platform_digest('docker://up/x@' + pinned, pinned, 'MIRROR_SOURCE_REGISTRY')

    def test_referrer_or_nested_index_is_never_the_platform_image(self):
        amd, pinned = 'sha256:' + 'b'*64, 'sha256:' + 'a'*64
        wanted = {'os': 'linux', 'architecture': 'amd64'}
        image = {'mediaType': mirror.MANIFESTS[0], 'digest': amd, 'platform': wanted}
        # Each names linux/amd64 in its descriptor, but none is an image the index can select.
        impostors = {
            'signature': {'mediaType': mirror.MANIFESTS[0], 'digest': 'sha256:' + 'd'*64, 'platform': wanted,
                          'artifactType': 'application/vnd.dev.cosign.artifact.sig.v1+json'},
            'attestation': {'mediaType': mirror.MANIFESTS[0], 'digest': 'sha256:' + 'e'*64, 'platform': wanted,
                            'annotations': {'vnd.docker.reference.type': 'attestation-manifest'}},
            'nested index': {'mediaType': mirror.INDEXES[0], 'digest': 'sha256:' + 'f'*64, 'platform': wanted},
        }
        path = self.root / 'images.txt'
        path.write_text(f'docker.io/library/example:1.0@{pinned} mirror/example\n')
        with mock.patch.dict(os.environ, {'MIRROR_PLATFORM': 'linux/amd64'}):
            for name, impostor in impostors.items():
                for children, found in (([impostor], 0), ([impostor, image], 1)):
                    listing = json.dumps({'schemaVersion': 2, 'manifests': children}).encode()
                    with self.subTest(name, children=len(children)), mock.patch.object(mirror, 'run', return_value=listing):
                        if found:
                            self.assertEqual(mirror.platform_digest('docker://up/x@' + pinned, pinned, 'MIRROR_SOURCE_REGISTRY'), amd)
                            continue
                        with self.assertRaisesRegex(mirror.MirrorError, 'found 0'):
                            mirror.platform_digest('docker://up/x@' + pinned, pinned, 'MIRROR_SOURCE_REGISTRY')
                        with mock.patch.object(mirror, 'copy') as transport, \
                                mock.patch.object(mirror, 'raw_digest', return_value=impostor['digest']):
                            self.assertEqual(mirror.main(['--catalog', str(path), 'sync']), 1)
                        transport.assert_not_called()
                        self.assertFalse(self.ledger.exists())

    def test_index_of_another_platform_without_platforms_is_not_mirrored(self):
        building = self.stage / 'building'
        child, _ = image_manifest(building, '{}.manifest.json')
        root = blob(building, {'schemaVersion': 2, 'manifests': [child]})
        index = (building / root['digest'][7:]).read_bytes()
        path = self.root / 'images.txt'
        path.write_text('docker.io/arm64v8/alpine:3.20@' + root['digest'] + ' mirror/alpine\n')
        raws = {False: index, True: b'{"os": "linux", "architecture": "arm64"}'}
        with mock.patch.dict(os.environ, {'MIRROR_PLATFORM': 'linux/amd64'}), \
                mock.patch.object(mirror, 'run', side_effect=lambda *args: raws['--config' in args]), \
                mock.patch.object(mirror, 'copy') as transport, \
                mock.patch.object(mirror, 'raw_digest', return_value=root['digest']):
            self.assertEqual(mirror.main(['--catalog', str(path), 'sync']), 1)
        transport.assert_not_called()
        self.assertFalse(self.ledger.exists())

    def test_single_image_of_another_platform_is_not_mirrored(self):
        building = self.stage / 'building'
        config = blob(building, {'architecture': 'arm64', 'os': 'linux'})
        root = blob(building, {'schemaVersion': 2, 'config': config, 'layers': []})
        directory = place(self.stage, building, root)
        path = self.root / 'images.txt'
        path.write_text('docker.io/arm64v8/alpine:3.20@' + root['digest'] + ' mirror/alpine\n')
        raws = {False: (directory / 'manifest.json').read_bytes(), True: (directory / config['digest'][7:]).read_bytes()}
        with mock.patch.dict(os.environ, {'MIRROR_PLATFORM': 'linux/amd64'}), \
                mock.patch.object(mirror, 'run', side_effect=lambda *args: raws['--config' in args]), \
                mock.patch.object(mirror, 'copy') as transport, \
                mock.patch.object(mirror, 'raw_digest', return_value=root['digest']):
            self.assertEqual(mirror.main(['--catalog', str(path), 'sync']), 1)
        transport.assert_not_called()
        self.assertFalse(self.ledger.exists())

    def test_latest_is_paired_with_its_version_tag(self):
        inspected = {'Labels': {'org.opencontainers.image.version': '8.10.2'}, 'Env': ['APP_VERSION=8.10.1']}
        with mock.patch.object(mirror, 'run', return_value=json.dumps(inspected).encode()) as call:
            self.assertEqual(mirror.app_version('docker://low/redis@sha256:' + 'a'*64, 'MIRROR_REGISTRY'), '8.10.2')
            self.assertNotIn('--override-arch=amd64', call.call_args.args)
            with mock.patch.dict(os.environ, {'MIRROR_PLATFORM': 'linux/amd64'}):
                mirror.app_version('docker://low/redis@sha256:' + 'a'*64, 'MIRROR_REGISTRY')
            self.assertIn('--override-arch=amd64', call.call_args.args)
        with mock.patch.object(mirror, 'run', side_effect=mirror.MirrorError('inspect timed out')), \
                self.assertRaisesRegex(mirror.MirrorError, 'cannot read the version'):
            mirror.app_version('docker://low/redis@sha256:' + 'a'*64, 'MIRROR_REGISTRY')
        # Without MIRROR_PLATFORM an index is read through one of its images, not the host's platform.
        index = {'schemaVersion': 2, 'manifests': [
            {'digest': 'sha256:' + 'd'*64, 'platform': {'os': 'unknown', 'architecture': 'unknown'}},
            {'digest': 'sha256:' + 'c'*64, 'platform': {'os': 'linux', 'architecture': 'arm64'}}]}
        with mock.patch.object(mirror, 'run', side_effect=[json.dumps(index).encode(),
                                                          json.dumps(inspected).encode()]) as call:
            self.assertEqual(mirror.app_version('docker://up/redis@sha256:' + 'a'*64, 'MIRROR_SOURCE_REGISTRY'), '8.10.2')
        self.assertEqual(call.call_args.args[-1], 'docker://up/redis@sha256:' + 'c'*64)
        for data, expected in (({'Env': ['APP_VERSION=8.10.1']}, '8.10.1'), ({'Labels': {'x': 'y'}}, ''),
                               ({'Labels': {'org.opencontainers.image.version': 'not a tag'}}, '')):
            with mock.patch.object(mirror, 'run', return_value=json.dumps(data).encode()):
                self.assertEqual(mirror.app_version('docker://low/redis', 'MIRROR_REGISTRY'), expected)
        stored = 'sha256:' + 'b'*64
        for version, expected in (('8.10.2', ['latest', '8.10.2']), ('', ['latest'])):
            with mock.patch.object(mirror, 'app_version', return_value=version):
                self.assertEqual(mirror.publish_tags('latest', stored, 'docker://up/redis', 'MIRROR_SOURCE_REGISTRY'), expected)
                self.assertEqual(mirror.publish_tags('3.20', stored, 'docker://up/redis', 'MIRROR_SOURCE_REGISTRY'), ['3.20'])

    def test_share_blobs_hardlinks_a_repeated_blob_and_keeps_it_readable(self):
        with tempfile.TemporaryDirectory() as directory:
            layout, blob = Path(directory), 'a' * 64
            for image in ('000001', '000002'):
                (layout / image).mkdir()
                (layout / image / blob).write_bytes(b'layer')
            mirror.share_blobs(layout, {})
            self.assertTrue((layout / '000001' / blob).samefile(layout / '000002' / blob))
            self.assertEqual((layout / '000002' / blob).read_bytes(), b'layer')
            with mock.patch.object(mirror.os, 'link', side_effect=OSError('no hardlinks')):
                (layout / '000003').mkdir()
                (layout / '000003' / blob).write_bytes(b'layer')
                mirror.share_blobs(layout, {})
            self.assertEqual((layout / '000003' / blob).read_bytes(), b'layer')

    def test_login_skips_a_registry_without_credentials_and_keeps_the_password_off_argv(self):
        os.environ.update({'MIRROR_REGISTRY_USERNAME': 'robot', 'MIRROR_REGISTRY_PASSWORD': 'pw',
                           'MIRROR_REGISTRY_TLS_VERIFY': 'false'})
        with mock.patch.object(mirror.subprocess, 'run', return_value=mock.Mock(returncode=0)) as ran, \
                mock.patch('builtins.print'):
            mirror.login()
        ran.assert_called_once()  # no MIRROR_SOURCE_REGISTRY_USERNAME: no docker.io login
        args, kwargs = ran.call_args
        self.assertEqual(args[0], ['skopeo', 'login', '--tls-verify=false', '--username', 'robot',
                                   '--password-stdin', 'low.example.internal'])
        self.assertEqual(kwargs['input'], b'pw')

    def test_a_source_in_the_target_registry_reads_with_the_target_settings(self):
        self.assertEqual(mirror.side_of('low.example.internal/team/runner:1.2@sha256:' + 'a'*64), 'MIRROR_REGISTRY')
        self.assertEqual(mirror.side_of('docker://low.example.internal/team/runner@sha256:' + 'a'*64), 'MIRROR_REGISTRY')
        self.assertEqual(mirror.side_of('docker.io/library/alpine:3.20'), None)
        os.environ['MIRROR_REGISTRY_TLS_VERIFY'] = 'false'
        self.assertEqual(mirror.options(mirror.side_of('low.example.internal/team/runner:1.2')), ['--tls-verify=false'])
        self.assertEqual(mirror.options(mirror.side_of('docker.io/library/alpine:3.20')), [])
        os.environ.update({'MIRROR_SOURCE_REGISTRY': 'mirror.example.internal:5000', 'MIRROR_SOURCE_REGISTRY_TLS_VERIFY': 'false'})
        self.assertEqual(mirror.options(mirror.side_of('mirror.example.internal:5000/a/b:1')), ['--tls-verify=false'])
        self.assertIsNone(mirror.side_of('quay.io/org/image:1'))
        self.assertEqual(mirror.options(mirror.side_of('quay.io/org/image:1')), [])  # TLS stays on for other hosts

    def test_login_without_a_username_logs_in_nowhere(self):
        with mock.patch.object(mirror.subprocess, 'run') as ran:
            mirror.login()  # a high registry without authentication
        ran.assert_not_called()


    def test_helm_charts_are_catalog_entries_without_a_platform(self):
        chart = {'schemaVersion': 2, 'config': {'mediaType': mirror.CHART_CONFIG},
                 'layers': [{'mediaType': mirror.CHART_LAYERS[0]}]}
        self.assertTrue(mirror.runnable(chart))
        self.assertFalse(mirror.runnable(chart | {'layers': [{'mediaType': 'text/plain'}]}))
        self.assertFalse(mirror.runnable(chart | {'layers': [{'mediaType': mirror.CHART_LAYERS[1]}]}))
        os.environ['MIRROR_PLATFORM'] = 'linux/amd64'
        with mock.patch.object(mirror, 'run', return_value=json.dumps(chart).encode()) as call:
            self.assertEqual(mirror.platform_digest('docker://up/chart@sha256:' + 'd'*64, 'sha256:' + 'd'*64, 'MIRROR_SOURCE_REGISTRY'),
                             'sha256:' + 'd'*64)
        self.assertEqual(call.call_count, 1)

    def test_a_helm_repository_chart_is_pinned_by_its_tarball_and_synced_as_an_oci_chart(self):
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode='w:gz') as tar:
            text = b'apiVersion: v2\nname: demo\ndescription: >\n  folded\nversion: 1.2.0\nappVersion: "4.5"\n'
            info = tarfile.TarInfo('demo/Chart.yaml')
            info.size = len(text)
            tar.addfile(info, io.BytesIO(text))
        tarball = archive.getvalue()
        digest = 'sha256:' + hashlib.sha256(tarball).hexdigest()
        index = ('apiVersion: v1\nentries:\n  demo:\n  - apiVersion: v2\n    digest: ' + 'a' * 64 + '\n    urls:\n'
                 '    - https://elsewhere.example.internal/demo-1.3.0.tgz\n    version: 1.3.0\n'
                 '  - annotations:\n      category: x\n    created: "2026-01-01"\n    digest: ' + digest[7:] +
                 '\n    name: demo\n    urls:\n    - charts/demo-1.2.0.tgz\n    version: 1.2.0\n')
        self.assertEqual(mirror.chart_url(index, digest), 'charts/demo-1.2.0.tgz')
        with self.assertRaisesRegex(mirror.MirrorError, 'no chart with digest'):
            mirror.chart_url(index, 'sha256:' + 'b' * 64)
        self.assertEqual(mirror.chart_metadata(tarball),
                         {'apiVersion': 'v2', 'name': 'demo', 'version': '1.2.0', 'appVersion': '4.5'})
        files = {'https://charts.example.internal/stable/index.yaml': index.encode(),
                 'https://charts.example.internal/stable/charts/demo-1.2.0.tgz': tarball}
        source = 'https://charts.example.internal/stable/demo:1.2.0'
        self.catalog.write_text(f'{source} team/charts/demo\n')
        unpinned = []
        self.assertEqual(mirror.catalog(self.catalog, unpinned), [])
        self.assertEqual(unpinned, [source])  # Renovate pins it
        self.catalog.write_text(f'{source}@{digest} team/charts/demo\n')
        self.addCleanup(mirror.chart_layout.cache_clear)
        with Registry(self) as registry, mock.patch.object(mirror, 'download', side_effect=files.__getitem__) as got:
            self.assertEqual(self.cli('sync'), 0)
            transfer = mirror.chart_layout(f'{source}@{digest}')[1]
            self.assertEqual(registry.tags, {f'{LOW}/team/charts/demo:1.2.0': transfer})
            mirror.chart_layout.cache_clear()
            self.assertEqual(self.cli('sync'), 0)  # the ledger remembers the manifest: nothing downloaded again
            self.assertEqual(got.call_count, 2)
        mirror.chart_layout.cache_clear()
        self.ledger.unlink()
        with mock.patch.object(mirror, 'download', side_effect=files.__getitem__) as got:
            mirror.pending(self.catalog, self.ledger)  # verify checks a chart sync copies next
        self.assertEqual(got.call_count, 2)
        mirror.chart_layout.cache_clear()
        files['https://charts.example.internal/stable/charts/demo-1.2.0.tgz'] = tarball + b'changed'
        with mock.patch.object(mirror, 'download', side_effect=files.__getitem__), \
                self.assertRaisesRegex(mirror.MirrorError, '1 chart.s. sync cannot download'):
            mirror.pending(self.catalog, self.ledger)
        with mock.patch.object(mirror, 'download', side_effect=files.__getitem__), \
                self.assertRaisesRegex(mirror.MirrorError, 'does not match the pinned digest'):
            mirror.chart_layout(f'{source}@{digest}')
        files['https://charts.example.internal/stable/index.yaml'] = index.replace('charts/demo-1.2.0.tgz', 'file:///etc/passwd').encode()
        with mock.patch.object(mirror, 'download', side_effect=files.__getitem__), \
                self.assertRaisesRegex(mirror.MirrorError, 'only an http'):
            mirror.chart_layout(f'{source}@{digest}')
        with self.assertRaisesRegex(mirror.MirrorError, 'Renovate pins it'):
            mirror.resolve_entry(source, 'team/charts/demo')
        self.assertIn('is not <Helm repository URL>/<chart>:<version>',
                      mirror.image_problem('https://charts.example.internal/:1', 'team/charts/demo'))

    def test_check_finds_images_the_mirror_lacks(self):
        digest = 'sha256:' + 'e'*64
        path = self.root / 'images.txt'
        path.write_text(f'docker.io/library/alpine:3.20@{digest} team-dev/library/alpine\n')
        containerfile = self.root / 'Containerfile'
        containerfile.write_text('ARG BASE=x\nFROM alpine:3.20 AS build\nFROM build\nFROM scratch\nFROM nginx AS nginx\n'
                                 'FROM --platform=linux/amd64 quay.example.internal/team-dev/library/alpine:3.20\n'
                                 'FROM ${BASE}\nFROM docker.io/library/busybox@' + digest + '\n')
        compose = self.root / 'compose.yaml'
        compose.write_text('services:\n  app:\n    image: "nginx:1.29"\n')
        with mock.patch('builtins.print') as said:
            with self.assertRaisesRegex(mirror.MirrorError, '1 image'):
                mirror.check_catalog(path, [str(containerfile)])  # a stage named like its image is still checked
            with self.assertRaisesRegex(mirror.MirrorError, '2 image'):
                mirror.check_catalog(path, [str(containerfile), str(compose)])
        self.assertIn(mock.call(f'missing: nginx:1.29 ({compose}:3)'), said.call_args_list)

    def test_add_files_expands_short_names_assumes_latest_skips_known_and_keeps_going(self):
        path = self.root / 'images.txt'
        path.write_text('# reviewed catalog\n\n'
                        'quay.io/prometheus/node-exporter:v1.9.1@sha256:' + 'e' * 64 + ' team/prometheus/node-exporter\n')
        lists = self.root / 'lists'
        lists.mkdir()
        (lists / 'b.txt').write_text('# monitoring\nprom/prometheus:v3.13.4\nquay.io/prometheus/node-exporter:v1.9.1\n')
        (lists / 'a.txt').write_text('alpine\nghcr.io/broken/Name:1\n')

        def resolve(source, target):
            if 'broken' in source:
                raise mirror.MirrorError('add needs registry/repo:tag and org/repo[/path]')
            name = source.split('@')[0]
            return mirror.parse_image(name + '@sha256:' + 'f' * 64, target), [name.rsplit(':', 1)[1]]

        with mock.patch.object(mirror, 'resolve_entry', side_effect=resolve), mock.patch('builtins.print') as said, \
                self.assertRaisesRegex(mirror.MirrorError, r'1 line\(s\) not added:\n  a.txt:2 ghcr.io/broken/Name:1'):
            mirror.add_files(path, [lists / 'a.txt', lists / 'b.txt'], prefix='team')
        printed = [c.args[0] for c in said.call_args_list]
        self.assertIn('expanded: alpine -> docker.io/library/alpine:latest', printed)
        self.assertIn('expanded: prom/prometheus:v3.13.4 -> docker.io/prom/prometheus:v3.13.4', printed)
        self.assertIn('already in the catalog: b.txt:3 quay.io/prometheus/node-exporter:v1.9.1 -> '
                      'team/prometheus/node-exporter:v1.9.1', printed)
        self.assertEqual(path.read_text().splitlines(), [
            '# reviewed catalog', '',
            'docker.io/library/alpine:latest@sha256:' + 'f' * 64 + ' team/library/alpine',
            'docker.io/prom/prometheus:v3.13.4@sha256:' + 'f' * 64 + ' team/prom/prometheus',
            'quay.io/prometheus/node-exporter:v1.9.1@sha256:' + 'e' * 64 + ' team/prometheus/node-exporter'])
        self.assertEqual(len(mirror.catalog(path)), 3)

    def test_write_catalog_moves_an_entrys_comment_with_it(self):
        path = self.root / 'images.txt'
        path.write_text('# header\nquay.io/z/z:1@sha256:' + 'a' * 64 + ' t/z\n# why b is pinned\n'
                        'docker.io/b/b:1@sha256:' + 'b' * 64 + ' t/b\n')
        mirror.write_catalog(path, ['ghcr.io/g/g:1@sha256:' + 'c' * 64 + ' t/g'])
        self.assertEqual([line.split('@')[0] for line in path.read_text().splitlines()],
                         ['# header', '# why b is pinned', 'docker.io/b/b:1', 'ghcr.io/g/g:1', 'quay.io/z/z:1'])



if __name__ == "__main__":
    unittest.main()
