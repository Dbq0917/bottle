# -*- coding: utf-8 -*-
""" Mount-point scoped sessions: cookie names/paths, rename aliases and
    persistent legacy cookie claims. """
import json
import multiprocessing
import os
import tempfile
import threading

import bottle
from bottle import Bottle, request, response
from .tools import ServerTestBase


def _claim_worker(registry_path, scope, queue):
    import bottle as b
    b.MountScopeRegistry._instances.clear()
    registry = b.MountScopeRegistry.get(registry_path)
    queue.put(registry.claim('session', scope))


class MountScopeTestBase(ServerTestBase):
    def setUp(self):
        ServerTestBase.setUp(self)
        fd, self.registry_path = tempfile.mkstemp(suffix='.json')
        os.close(fd)
        os.unlink(self.registry_path)
        bottle.MountScopeRegistry._instances.clear()
        self.app.config['mount.registry_path'] = self.registry_path
        self.sub = Bottle()

    def tearDown(self):
        bottle.MountScopeRegistry._instances.clear()
        try:
            os.unlink(self.registry_path)
        except FileNotFoundError:
            pass
        ServerTestBase.tearDown(self)

    @property
    def registry(self):
        return bottle.MountScopeRegistry.get(self.registry_path)

    def set_cookie_header(self, name, value):
        return {'HTTP_COOKIE': '%s=%s' % (name, value)}


class TestScopeNormalization(MountScopeTestBase):
    def test_normalize(self):
        normalize = bottle.normalize_mount_scope
        self.assertEqual('', normalize('/'))
        self.assertEqual('', normalize(''))
        self.assertEqual('', normalize('///'))
        self.assertEqual('/foo', normalize('/foo'))
        self.assertEqual('/foo', normalize('/foo/'))
        self.assertEqual('/foo', normalize('//foo//'))
        self.assertEqual('/foo/bar', normalize('/foo/bar/'))

    def test_slash_spelling_shares_scope(self):
        @self.sub.route('/cookie')
        def set_it():
            response.set_cookie('a', '1')

        self.app.mount('/foo/', self.sub)
        header = self.urlopen('/foo/cookie')['header']['Set-Cookie']
        self.assertEqual('a__foo=1; Path=/foo/', header)
        # The registry collapses all slash spellings into one scope.
        self.assertEqual(['/foo'], list(self.registry._state['scopes']))
        self.assertEqual('/foo', bottle.normalize_mount_scope('/foo//'))


class TestScopedCookies(MountScopeTestBase):
    def _login_app(self):
        @self.sub.route('/login')
        def login():
            response.set_cookie('session', 'token')
            return 'ok'

        @self.sub.route('/who')
        def who():
            return request.get_cookie('session', default='none')

    def test_cookie_name_and_path_follow_scope(self):
        self._login_app()
        self.app.mount('/site/', self.sub)
        header = self.urlopen('/site/login')['header']['Set-Cookie']
        self.assertEqual('session__site=token; Path=/site/', header)

    def test_two_mount_points_do_not_kick_each_other(self):
        self._login_app()
        other = Bottle()

        @other.route('/who')
        def who_other():
            return request.get_cookie('session', default='none')

        self.app.mount('/a/', self.sub)
        self.app.mount('/b/', other)

        result = self.urlopen('/a/who',
                              env=self.set_cookie_header('session__a', 'A'))
        self.assertEqual(b'A', result['body'])
        result = self.urlopen('/b/who',
                              env=self.set_cookie_header('session__b', 'B'))
        self.assertEqual(b'B', result['body'])
        # The sibling scope's cookie must not be readable here.
        result = self.urlopen('/b/who',
                              env=self.set_cookie_header('session__a', 'A'))
        self.assertEqual(b'none', result['body'])

    def test_explicit_path_is_respected(self):
        @self.sub.route('/p')
        def p():
            response.set_cookie('z', '1', path='/custom')
            return ''

        self.app.mount('/site/', self.sub)
        header = self.urlopen('/site/p')['header']['Set-Cookie']
        self.assertEqual('z__site=1; Path=/custom', header)

    def test_delete_cookie_uses_same_scope(self):
        @self.sub.route('/logout')
        def logout():
            response.delete_cookie('session')
            return ''

        self.app.mount('/site/', self.sub)
        header = self.urlopen('/site/logout')['header']['Set-Cookie']
        self.assertIn('session__site=', header)
        self.assertIn('Path=/site/', header)
        self.assertIn('Max-Age=-1', header)


class TestRootAppUnchanged(MountScopeTestBase):
    def test_root_cookie_name_and_path_unchanged(self):
        @self.app.route('/cookie')
        def cookie():
            response.set_cookie('k', 'v')
            return ''

        header = self.urlopen('/cookie')['header']['Set-Cookie']
        self.assertEqual('k=v', header)

    def test_root_reads_plain_cookie(self):
        @self.app.route('/who')
        def who():
            return request.get_cookie('k', default='none')

        result = self.urlopen('/who', env=self.set_cookie_header('k', 'plain'))
        self.assertEqual(b'plain', result['body'])
        self.assertNotIn('Set-Cookie', result['header'])

    def test_root_explicit_path_still_works(self):
        @self.app.route('/cookie')
        def cookie():
            response.set_cookie('c', 'c', path='/')
            return ''

        header = self.urlopen('/cookie')['header']['Set-Cookie']
        self.assertEqual('c=c; Path=/', header)


class TestWsgiMountScope(MountScopeTestBase):
    def test_wsgi_mount_records_normalized_scope(self):
        def wsgi_app(environ, start_response):
            self.assertEqual('/widget',
                             environ.get('bottle.mount_scope'))
            start_response('200 OK', [('Content-Type', 'text/plain')])
            return [b'ok']

        self.app.mount('/widget//', wsgi_app)
        result = self.urlopen('/widget/')
        self.assertEqual(b'ok', result['body'])
        self.assertIn('/widget', self.registry._state['scopes'])


class TestLegacyCookieClaim(MountScopeTestBase):
    def _mount_two(self):
        @self.sub.route('/who')
        def who_a():
            return request.get_cookie('session', default='none')

        other = Bottle()

        @other.route('/who')
        def who_b():
            return request.get_cookie('session', default='none')

        self.app.mount('/a/', self.sub)
        self.app.mount('/b/', other)
        return other

    def test_only_one_mount_claims_legacy_cookie(self):
        self._mount_two()
        legacy = self.set_cookie_header('session', 'OLD')

        first = self.urlopen('/a/who', env=legacy)
        self.assertEqual(b'OLD', first['body'])
        # Reading the legacy cookie migrates it onto the scoped name.
        self.assertEqual(
            'session__a=OLD; Path=/a/',
            first['header']['Set-Cookie'])

        second = self.urlopen('/b/who', env=legacy)
        self.assertEqual(b'none', second['body'])
        self.assertNotIn('Set-Cookie', second['header'])

        self.assertEqual('/a', self.registry.claimant('session'))

    def test_claim_survives_restart(self):
        self._mount_two()
        self.urlopen('/a/who', env=self.set_cookie_header('session', 'OLD'))

        # Simulate a fresh process: drop the cached singleton and re-open the
        # registry from the persisted file.
        bottle.MountScopeRegistry._instances.clear()
        restarted = bottle.MountScopeRegistry.get(self.registry_path)
        self.assertEqual('/a', restarted.claimant('session'))

        result = self.urlopen('/b/who',
                              env=self.set_cookie_header('session', 'OLD'))
        self.assertEqual(b'none', result['body'])

    def test_concurrent_threads_claim_once(self):
        self._mount_two()
        winners = []

        def hit(scope):
            result = self.urlopen(
                '/%s/who' % scope,
                env=self.set_cookie_header('session', 'OLD'))
            if result['body'] == b'OLD':
                winners.append(scope)

        threads = [threading.Thread(target=hit, args=('a',)),
                   threading.Thread(target=hit, args=('b',))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(1, len(winners))
        self.assertEqual(1, len(set(winners)))

    def test_concurrent_processes_claim_once(self):
        self._mount_two()
        context = multiprocessing.get_context('spawn')
        queue = context.Queue()

        processes = [
            context.Process(target=_claim_worker,
                            args=(self.registry_path, '/a', queue)),
            context.Process(target=_claim_worker,
                            args=(self.registry_path, '/b', queue)),
        ]
        for process in processes:
            process.start()
        owners = {queue.get() for _ in processes}
        for process in processes:
            process.join()
        # Exactly one owner across both processes; which one wins depends on
        # scheduling, but they must never both claim the legacy cookie.
        self.assertEqual(1, len(owners))
        self.assertIn(next(iter(owners)), {'/a', '/b'})


class TestRenameAliases(MountScopeTestBase):
    def _renamed_app(self):
        @self.sub.route('/who')
        def who():
            return request.get_cookie('session', default='none')

        self.app.mount('/new/', self.sub, aliases=['/old/'])

    def test_alias_is_persisted(self):
        self._renamed_app()
        data = json.load(open(self.registry_path))
        self.assertEqual('/new', data['aliases']['/old'])
        self.assertEqual(['/old'], data['scopes']['/new'])

    def test_old_scoped_cookie_keeps_working(self):
        self._renamed_app()
        result = self.urlopen(
            '/new/who', env=self.set_cookie_header('session__old', 'OLD'))
        self.assertEqual(b'OLD', result['body'])
        # And is migrated to the new scope name.
        self.assertEqual(
            'session__new=OLD; Path=/new/',
            result['header']['Set-Cookie'])

    def test_alias_survives_restart(self):
        self._renamed_app()
        bottle.MountScopeRegistry._instances.clear()
        result = self.urlopen(
            '/new/who', env=self.set_cookie_header('session__old', 'OLD'))
        self.assertEqual(b'OLD', result['body'])

    def test_normalization_makes_alias_spelling_robust(self):
        @self.sub.route('/who')
        def who():
            return request.get_cookie('session', default='none')

        self.app.mount('/new/', self.sub, aliases=['/old//'])
        self.assertEqual('/new', self.registry._state['aliases']['/old'])
        result = self.urlopen(
            '/new/who', env=self.set_cookie_header('session__old', 'X'))
        self.assertEqual(b'X', result['body'])


class TestRegistryPersistence(MountScopeTestBase):
    def test_registry_file_is_json_and_persistent(self):
        self.registry.register('/x', ['/y'])
        self.registry.claim('sid', '/x')
        reloaded = bottle.MountScopeRegistry(self.registry_path)
        self.assertEqual('/x', reloaded.claimant('sid'))
        self.assertIn('/y', reloaded.scope_names('/x'))

    def test_alias_written_elsewhere_is_observed(self):
        # A second registry instance (e.g. another process) records a rename
        # after this instance was created. Reads under the lock must pick up
        # the freshly persisted mapping instead of a stale snapshot.
        writer = bottle.MountScopeRegistry(self.registry_path)
        reader = bottle.MountScopeRegistry(self.registry_path)
        writer.register('/new', ['/old'])
        self.assertIn('/old', reader.scope_names('/new'))
        self.assertEqual('/new', reader.resolve('/old'))

    def test_corrupted_file_self_heals(self):
        with open(self.registry_path, 'w', encoding='utf8') as handle:
            handle.write('{broken json')
        registry = bottle.MountScopeRegistry.get(self.registry_path)
        self.assertEqual(
            {'scopes': {}, 'aliases': {}, 'claims': {}}, registry._state)
        registry.register('/x', [])
        self.assertEqual({'scopes': {'/x': []}, 'aliases': {}, 'claims': {}},
                         json.load(open(self.registry_path)))

    def test_in_memory_registry_without_path(self):
        registry = bottle.MountScopeRegistry('')
        self.assertTrue(registry._memory)
        self.assertEqual('/x', registry.claim('sid', '/x'))
        self.assertEqual('/x', registry.claimant('sid'))
        self.assertEqual('/x', registry.claim('sid', '/other'))
