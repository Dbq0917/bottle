# -*- coding: utf-8 -*-
import json
import os
import shutil
import tempfile
import threading
import time
import unittest

import wsgiref.util

import bottle
from bottle import (Bottle, PageCache, PageCachePlugin, PageCacheMiddleware,
                    view)


class PageCacheTestBase(unittest.TestCase):

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.cache_dir = os.path.join(self.tmpdir, 'cache')
        self.views = os.path.join(self.tmpdir, 'views')
        os.makedirs(self.views)
        with open(os.path.join(self.views, 'page.tpl'), 'w',
                  encoding='utf8') as handle:
            handle.write('<b>{{value}}</b>')
        self.old_path = bottle.TEMPLATE_PATH
        bottle.TEMPLATE_PATH = [self.views]
        bottle.TEMPLATES.clear()

    def tearDown(self):
        bottle.TEMPLATE_PATH = self.old_path
        bottle.TEMPLATES.clear()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def call(self, app, path, query='', headers=None, method='GET'):
        environ = {}
        wsgiref.util.setup_testing_defaults(environ)
        environ['PATH_INFO'] = path
        environ['QUERY_STRING'] = query
        environ['REQUEST_METHOD'] = method
        for name, value in (headers or {}).items():
            environ['HTTP_' + name.upper().replace('-', '_')] = value
        response = {}

        def start_response(status, headerlist, exc_info=None):
            response['status'] = status
            response['headers'] = headerlist
            return lambda data: None

        body = b''.join(app(environ, start_response))
        response['body'] = body
        return response


class TestPageCacheStorage(PageCacheTestBase):

    def test_shared_store_and_restart(self):
        first = PageCache(self.cache_dir, namespace='articles')
        entry = first.store('article/1', 'rendered page', template='v1')
        self.assertEqual(b'rendered page', entry.body_bytes)

        second = PageCache(self.cache_dir, namespace='articles')
        loaded = second.load('article/1', template='v1')
        self.assertEqual(b'rendered page', loaded.body_bytes)
        self.assertEqual(200, loaded['status'])

    def test_legacy_plain_text_is_recognized(self):
        cache = PageCache(self.cache_dir)
        path = cache.entry_path('legacy')
        with open(path, 'w', encoding='utf8') as handle:
            handle.write('<p>old plain text page</p>')

        entry = cache.load('legacy')
        self.assertEqual(b'<p>old plain text page</p>', entry.body_bytes)
        self.assertEqual(200, entry['status'])
        self.assertEqual([], entry['headers'])
        self.assertEqual('', entry['template'])

    def test_legacy_json_string_is_recognized(self):
        cache = PageCache(self.cache_dir)
        with open(cache.entry_path('legacy-json'), 'w',
                  encoding='utf8') as handle:
            json.dump('<p>json string page</p>', handle)

        entry = cache.load('legacy-json')
        self.assertEqual(b'<p>json string page</p>', entry.body_bytes)

    def test_missing_fields_are_filled(self):
        cache = PageCache(self.cache_dir)
        with open(cache.entry_path('partial'), 'w',
                  encoding='utf8') as handle:
            json.dump({'body': 'partial body'}, handle)

        entry = cache.load('partial')
        self.assertEqual(b'partial body', entry.body_bytes)
        self.assertEqual(200, entry['status'])
        self.assertEqual([], entry['headers'])
        self.assertIsNone(entry['ttl'])

    def test_template_change_invalidates_old_page(self):
        cache = PageCache(self.cache_dir)
        cache.store('page', 'old body', template='template-v1')
        self.assertIsNone(cache.load('page', template='template-v2'))
        self.assertFalse(os.path.exists(cache.entry_path('page')))

    def test_corrupted_entry_only_loses_itself(self):
        cache = PageCache(self.cache_dir)
        cache.store('good', 'good page')
        cache.store('bad', 'bad page')
        with open(cache.entry_path('bad'), 'w', encoding='utf8') as handle:
            handle.write('{"body": "half written')

        self.assertEqual(b'good page', cache.load('good').body_bytes)
        self.assertIsNone(cache.load('bad'))
        self.assertTrue(os.path.isdir(cache.quarantine_dir))
        self.assertEqual(b'good page',
                         PageCache(self.cache_dir).load('good').body_bytes)

    def test_atomic_write_leaves_no_temporary_file(self):
        cache = PageCache(self.cache_dir)
        cache.store('atomic', 'complete')
        leftovers = [name for name in os.listdir(self.cache_dir)
                     if name.endswith('.tmp')]
        self.assertEqual([], leftovers)

    def test_legacy_entry_adopts_template_version(self):
        cache = PageCache(self.cache_dir)
        with open(cache.entry_path('adopt'), 'w', encoding='utf8') as handle:
            handle.write('legacy body')
        entry = cache.load('adopt', template='current-template')
        self.assertEqual(b'legacy body', entry.body_bytes)
        self.assertEqual('current-template', entry['template'])

        migrated = PageCache(self.cache_dir).load(
            'adopt', template='current-template')
        self.assertEqual(b'legacy body', migrated.body_bytes)
        self.assertIsNone(PageCache(self.cache_dir).load(
            'adopt', template='newer-template'))

    def test_ttl_expiry_is_per_entry(self):
        cache = PageCache(self.cache_dir)
        cache.store('short', 'short', ttl=0.01)
        cache.store('long', 'long', ttl=60)
        time.sleep(0.03)
        self.assertIsNone(cache.load('short'))
        self.assertEqual(b'long', cache.load('long').body_bytes)


class TestPageCachePlugin(PageCacheTestBase):

    def setUp(self):
        super(TestPageCachePlugin, self).setUp()
        self.calls = []

    def make_app(self, namespace='', **options):
        app = Bottle()
        plugin = PageCachePlugin(
            path=self.cache_dir, namespace=namespace,
            template_lookup=[self.views], **options)
        app.install(plugin)
        return app, plugin

    def test_second_request_reuses_rendered_page(self):
        app, plugin = self.make_app()

        @app.route('/article/<article_id>', template='page')
        def article(article_id):
            self.calls.append(article_id)
            return {'value': article_id}

        first = self.call(app, '/article/1')
        second = self.call(app, '/article/1')
        self.assertIn(b'<b>1</b>', first['body'])
        self.assertEqual(first['body'], second['body'])
        self.assertEqual(['1'], self.calls)
        self.assertEqual(1, plugin.cache.stats()['stores'])

    def test_two_instances_and_restart_share_the_same_page(self):
        app1, _ = self.make_app(namespace='articles')

        @app1.route('/article/<article_id>', template='page')
        def article1(article_id):
            self.calls.append(article_id)
            return {'value': article_id}

        self.call(app1, '/article/42')

        app2, _ = self.make_app(namespace='articles')

        @app2.route('/article/<article_id>', template='page')
        def article2(article_id):
            self.calls.append(article_id)
            return {'value': article_id}

        self.call(app2, '/article/42')
        self.assertEqual(['42'], self.calls)

        app3, _ = self.make_app(namespace='articles')

        @app3.route('/article/<article_id>', template='page')
        def article3(article_id):
            self.calls.append(article_id)
            return {'value': article_id}

        self.call(app3, '/article/42')
        self.assertEqual(['42'], self.calls)

    def test_concurrent_cold_requests_render_once(self):
        app, plugin = self.make_app(lock_timeout=5)

        @app.route('/slow', template='page')
        def slow():
            self.calls.append('slow')
            time.sleep(0.05)
            return {'value': 'slow'}

        results = []

        def request():
            results.append(self.call(app, '/slow')['body'])

        threads = [threading.Thread(target=request) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(['slow'], self.calls)
        self.assertEqual(1, len(set(results)))
        self.assertEqual(1, plugin.cache.stats()['renders'])

    def test_changed_template_invalidates_cached_page(self):
        app, plugin = self.make_app()

        @app.route('/changing', template='page')
        def changing():
            self.calls.append('changing')
            return {'value': 'same'}

        self.call(app, '/changing')
        template_path = os.path.join(self.views, 'page.tpl')
        with open(template_path, 'w', encoding='utf8') as handle:
            handle.write('<i>{{value}}</i>')

        result = self.call(app, '/changing')
        self.assertIn(b'<i>same</i>', result['body'])
        self.assertEqual(['changing', 'changing'], self.calls)
        self.assertEqual(1, plugin.cache.stats()['invalidations'])

    def test_view_decorator_template_is_versioned(self):
        app, plugin = self.make_app()

        @app.route('/viewed')
        @view('page')
        def viewed():
            self.calls.append('viewed')
            return {'value': 'viewed'}

        self.call(app, '/viewed')
        template_path = os.path.join(self.views, 'page.tpl')
        with open(template_path, 'w', encoding='utf8') as handle:
            handle.write('<i>{{value}}</i>')

        result = self.call(app, '/viewed')
        self.assertIn(b'<i>viewed</i>', result['body'])
        self.assertEqual(['viewed', 'viewed'], self.calls)

    def test_credential_form_is_never_frozen(self):
        app, plugin = self.make_app()

        @app.route('/signup')
        def signup():
            self.calls.append('signup')
            return ('<form method="post">'
                    '<input type="hidden" name="csrf_token" value="%s">'
                    '</form>' % time.time())

        first = self.call(app, '/signup')['body']
        second = self.call(app, '/signup')['body']
        self.assertNotEqual(first, second)
        self.assertEqual(['signup', 'signup'], self.calls)
        self.assertEqual(0, plugin.cache.stats()['stores'])

    def test_changed_request_credential_is_not_served_from_cache(self):
        app, plugin = self.make_app()

        @app.route('/download')
        def download():
            token = bottle.request.query.get('token', '')
            self.calls.append(token)
            return 'token:%s' % token

        first = self.call(app, '/download', query='token=one')['body']
        second = self.call(app, '/download', query='token=two')['body']
        self.assertEqual(b'token:one', first)
        self.assertEqual(b'token:two', second)
        self.assertEqual(['one', 'two'], self.calls)

    def test_cached_form_keeps_html_escaping(self):
        app, plugin = self.make_app()

        @app.route('/escaped')
        def escaped():
            self.calls.append('escaped')
            return ('<form><input name="q" value="'
                    '&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt;') \
                + '"></form>'

        first = self.call(app, '/escaped')['body']
        second = self.call(app, '/escaped')['body']
        self.assertEqual(first, second)
        self.assertEqual(['escaped'], self.calls)
        self.assertIn(b'&lt;script&gt;', second)
        self.assertNotIn(b'<script>alert', second)
        self.assertEqual(1, plugin.cache.stats()['stores'])

    def test_cached_template_form_replays_escaped_value(self):
        with open(os.path.join(self.views, 'form_value.tpl'), 'w',
                  encoding='utf8') as handle:
            handle.write(
                '<form><input name="q" value="{{value}}"></form>')

        app, plugin = self.make_app()
        evil = '<script>alert("x")</script>'

        @app.route('/template-form', template='form_value')
        def template_form():
            self.calls.append('template-form')
            return {'value': evil}

        first = self.call(app, '/template-form')['body']
        second = self.call(app, '/template-form')['body']
        self.assertEqual(first, second)
        self.assertEqual(['template-form'], self.calls)
        self.assertIn(b'&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt;',
                      second)
        self.assertNotIn(b'<script>alert("x")</script>', second)
        self.assertEqual(1, plugin.cache.stats()['stores'])

    def test_cache_vary_builds_separate_entries(self):
        app, plugin = self.make_app(vary='lang')

        @app.route('/welcome')
        def welcome():
            lang = bottle.request.query.get('lang', 'en')
            self.calls.append(lang)
            return 'hello:%s' % lang

        self.call(app, '/welcome', query='lang=en')
        self.call(app, '/welcome', query='lang=fr')
        self.call(app, '/welcome', query='lang=en')
        self.assertEqual(['en', 'fr'], self.calls)
        self.assertEqual(2, plugin.cache.stats()['stores'])

    def test_ordinary_headers_do_not_disable_cache(self):
        app, plugin = self.make_app()

        @app.route('/ordinary')
        def ordinary():
            self.calls.append('ordinary')
            return 'ordinary page'

        self.call(app, '/ordinary',
                  headers={'Accept-Encoding': 'gzip, deflate'})
        self.call(app, '/ordinary',
                  headers={'Accept-Encoding': 'gzip, deflate'})
        self.assertEqual(['ordinary'], self.calls)
        self.assertEqual(1, plugin.cache.stats()['stores'])

    def test_corrupt_entry_is_rebuilt_and_later_reused(self):
        app, plugin = self.make_app()

        @app.route('/rebuild')
        def rebuild():
            self.calls.append('rebuild')
            return 'rebuilt page'

        first = self.call(app, '/rebuild')['body']
        key = plugin._key_for(
            app.routes[0], plugin._template_for_route(app.routes[0]))
        with open(plugin.cache.entry_path(key), 'w',
                  encoding='utf8') as handle:
            handle.write('{"body": "cut off')

        second = self.call(app, '/rebuild')['body']
        third = self.call(app, '/rebuild')['body']
        self.assertEqual(b'rebuilt page', first)
        self.assertEqual(first, second)
        self.assertEqual(second, third)
        self.assertEqual(['rebuild', 'rebuild'], self.calls)
        self.assertTrue(os.path.isdir(plugin.cache.quarantine_dir))

    def test_set_cookie_response_is_not_cached(self):
        app, plugin = self.make_app()

        @app.route('/session')
        def session_route():
            self.calls.append('session')
            bottle.response.set_cookie('sid', str(time.time()))
            return 'session page'

        self.call(app, '/session')
        self.call(app, '/session')
        self.assertEqual(['session', 'session'], self.calls)
        self.assertEqual(0, plugin.cache.stats()['stores'])

    def test_cache_false_route_is_rendered_every_time(self):
        app, plugin = self.make_app()

        @app.route('/live', cache=False)
        def live():
            self.calls.append('live')
            return str(time.time())

        first = self.call(app, '/live')['body']
        second = self.call(app, '/live')['body']
        self.assertNotEqual(first, second)
        self.assertEqual(['live', 'live'], self.calls)
        self.assertEqual(0, plugin.cache.stats()['stores'])


class TestPageCacheMiddleware(PageCacheTestBase):

    def test_full_response_status_and_headers_are_reused(self):
        app = Bottle()
        calls = []

        @app.route('/page')
        def page():
            calls.append('page')
            bottle.response.status = 201
            bottle.response.set_header('X-Page', 'cached')
            return 'middleware body'

        middleware = PageCacheMiddleware(
            app, path=self.cache_dir)
        first = self.call(middleware, '/page')
        second = self.call(middleware, '/page')
        self.assertEqual(first['body'], second['body'])
        self.assertEqual('201 Created', second['status'])
        self.assertEqual('cached',
                         dict((name, value) for name, value
                              in second['headers']).get('X-Page'))
        self.assertEqual(['page'], calls)

    def test_form_with_credential_is_not_cached_by_middleware(self):
        app = Bottle()
        calls = []

        @app.route('/form')
        def form():
            calls.append('form')
            return '<form><input type="hidden" name="csrf_token" value="%s">' \
                '</form>' % time.time()

        middleware = PageCacheMiddleware(app, path=self.cache_dir)
        first = self.call(middleware, '/form')['body']
        second = self.call(middleware, '/form')['body']
        self.assertNotEqual(first, second)
        self.assertEqual(['form', 'form'], calls)
        self.assertEqual(0, middleware.cache.stats()['stores'])


if __name__ == '__main__':
    unittest.main()
