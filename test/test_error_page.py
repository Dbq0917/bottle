import json
import os
import tempfile
import time
import unittest

import bottle
from bottle import ErrorPageStore
from .tools import ServerTestBase


class ErrorPageStoreTestBase(unittest.TestCase):

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.path = os.path.join(self.tmpdir, 'error-page.json')
        self.store = ErrorPageStore(self.path)

    @staticmethod
    def expected_defaults(version=0):
        data = dict(bottle.ERROR_PAGE_DEFAULTS)
        data['version'] = version
        return data

    def _read_disk(self):
        with open(self.path, encoding='utf-8') as handle:
            return handle.read()


class TestSharedAndAtomic(ErrorPageStoreTestBase):
    """ Several nodes/processes sharing one file must see the same page, and
        a crash mid-write must never destroy the previously active page. """

    def test_two_stores_share_one_file(self):
        self.store.save(title='Node A title', message='hello')
        other = ErrorPageStore(self.path)
        data = other.load()
        self.assertEqual('Node A title', data['title'])
        self.assertEqual('hello', data['message'])

    def test_change_visible_to_other_store_on_next_load(self):
        self.store.save(title='v1')
        other = ErrorPageStore(self.path)
        self.assertEqual('v1', other.load()['title'])

        self.store.save(title='v2')
        self.assertEqual('v2', other.load()['title'])

    def test_no_tmp_file_left_behind(self):
        self.store.save(title='persisted')
        leftovers = [name for name in os.listdir(self.tmpdir)
                     if name.startswith('.error-page-')]
        self.assertEqual([], leftovers)
        self.assertIn('persisted', self._read_disk())

    def test_truncated_write_keeps_previous_page(self):
        self.store.save(title='good version')
        good = self._read_disk()

        # Simulate a power loss halfway through a write: a temp file exists
        # with partial content, but the active document is untouched.
        tmp = os.path.join(self.tmpdir, '.error-page-crash.tmp')
        with open(tmp, 'w', encoding='utf-8') as handle:
            handle.write('{"title": "half written')
        data = self.store.load()
        self.assertEqual('good version', data['title'])
        self.assertEqual(good, self._read_disk())

    def test_replace_is_atomic_single_document(self):
        for index in range(5):
            self.store.save(title='version %d' % index)
            data = ErrorPageStore(self.path).load()
            self.assertEqual('version %d' % index, data['title'])


class TestLegacyAndCorruption(ErrorPageStoreTestBase):
    """ Old plain-text files keep working; broken documents are quarantined
        and never take the rest of the state down. """

    def test_legacy_plain_text_template_is_migrated(self):
        legacy = '<h1>Legacy {{status}} page</h1>'
        with open(self.path, 'w', encoding='utf-8') as handle:
            handle.write(legacy)

        data = self.store.load()
        self.assertEqual(legacy, data['template'])
        self.assertEqual(bottle.ERROR_PAGE_DEFAULTS['title'], data['title'])

        # The file is upgraded to JSON and stays readable.
        migrated = ErrorPageStore(self.path).load()
        self.assertEqual(legacy, migrated['template'])

    def test_missing_fields_get_defaults(self):
        with open(self.path, 'w', encoding='utf-8') as handle:
            json.dump({'title': 'Only a title'}, handle)
        data = self.store.load()
        self.assertEqual('Only a title', data['title'])
        self.assertEqual('', data['message'])
        self.assertEqual('', data['template'])

    def test_missing_file_uses_defaults(self):
        data = self.store.load()
        self.assertEqual(self.expected_defaults(), data)

    def test_corrupt_json_is_quarantined_and_defaulted(self):
        payload = b'{"title": "broken", "message": }'
        with open(self.path, 'wb') as handle:
            handle.write(payload)

        data = self.store.load()
        self.assertEqual(self.expected_defaults(), data)

        quarantined = os.listdir(self.store.quarantine_dir)
        self.assertTrue(any(name.endswith('.error-page') for name in quarantined))
        stored = [name for name in quarantined if name.endswith('.error-page')][0]
        with open(os.path.join(self.store.quarantine_dir, stored), 'rb') as handle:
            self.assertEqual(payload, handle.read())

    def test_truncated_json_is_treated_as_corrupt(self):
        with open(self.path, 'w', encoding='utf-8') as handle:
            handle.write('{"title": "cut off')
        data = self.store.load()
        self.assertEqual(self.expected_defaults(), data)
        self.assertTrue(os.path.isdir(self.store.quarantine_dir))

    def test_corruption_does_not_break_later_good_writes(self):
        with open(self.path, 'w', encoding='utf-8') as handle:
            handle.write('{not json at all')
        self.store.load()
        self.store.save(title='recovered')
        self.assertEqual('recovered', ErrorPageStore(self.path).load()['title'])

    def test_non_string_fields_are_rejected(self):
        with open(self.path, 'w', encoding='utf-8') as handle:
            json.dump({'title': 123}, handle)
        data = self.store.load()
        self.assertEqual(self.expected_defaults(), data)


class TestRendering(ErrorPageStoreTestBase):

    def test_dynamic_values_are_html_escaped(self):
        evil = '<script>alert("x")</script>'
        html = self.store.render(status=404, url=evil, message=evil)
        self.assertNotIn('<script>', html)
        self.assertIn('&lt;script&gt;', html)
        self.assertIn('&quot;x&quot;', html)

    def test_stored_template_used_for_rendering(self):
        self.store.save(template='<b>{{status}}</b>: {{message}}')
        html = self.store.render(status=500, url='/u', message='boom')
        self.assertIn('<b>500</b>: boom', html)

    def test_broken_stored_template_falls_back_to_default(self):
        self.store.save(template='% if\nbroken')
        html = self.store.render(status=503, url='/u', message='down')
        self.assertIn('<form', html)
        self.assertIn('503', html)

    def test_default_page_contains_feedback_form(self):
        html = self.store.render(status=404, url='/missing', message='nope')
        self.assertIn('<form', html)
        self.assertIn('name="feedback"', html)
        self.assertIn('textarea', html)

    def test_status_placeholder_in_title_expands(self):
        self.store.save(title='Oops {{status}} happened')
        html = self.store.render(status=418, url='/tea', message='')
        self.assertIn('Oops 418 happened', html)

    def test_default_and_404_share_same_look(self):
        body_404 = self.store.render(404, '/a', 'missing')
        body_500 = self.store.render(500, '/b', 'broken')
        marker = '<form method="post" action="/_error_feedback">'
        self.assertIn(marker, body_404)
        self.assertIn(marker, body_500)


class TestCaching(ErrorPageStoreTestBase):

    def test_unchanged_file_does_not_reload(self):
        self.store.save(title='cached')
        first = self.store.load()
        self.assertEqual(first, self.store.load())

        # The cached version survives a temporary read error on the next call
        # only until the file is actually gone; then defaults take over.
        os.replace(self.path, self.path + '.moved')
        try:
            self.assertEqual(self.expected_defaults(), self.store.load())
        finally:
            os.replace(self.path + '.moved', self.path)

    def test_cache_refreshes_after_mtime_change(self):
        self.store.save(title='first')
        self.assertEqual('first', self.store.load()['title'])
        time.sleep(0.02)
        with open(self.path, 'w', encoding='utf-8') as handle:
            json.dump({'title': 'second', 'message': '', 'template': ''}, handle)
        self.assertEqual('second', self.store.load()['title'])

    def test_reset_forces_reload(self):
        self.store.save(title='one')
        self.store.reset()
        self.assertEqual('one', self.store.load()['title'])

    def test_unchanged_stats_skip_disk_read(self):
        self.store.save(title='hot')
        self.store.load()
        real_read = self.store._read_bytes
        reads = []

        def tracking_read():
            reads.append(1)
            return real_read()

        self.store._read_bytes = tracking_read
        for _ in range(10):
            self.store.load()
        self.assertEqual([], reads)


class TestErrorPageThroughApp(ServerTestBase):

    def setUp(self):
        super().setUp()
        self.tmpdir = tempfile.mkdtemp()
        self.page_path = os.path.join(self.tmpdir, 'error-page.json')
        self.app.config['error_page.path'] = self.page_path
        del self.app.error_page_store
        self.app.error_page_store = ErrorPageStore(self.page_path)

    def test_404_renders_default_page_with_form(self):
        result = self.urlopen('/does/not/exist')
        self.assertEqual(404, result['code'])
        self.assertIn(b'<form', result['body'])
        self.assertIn(b'name="feedback"', result['body'])

    def test_feedback_form_is_submittable_and_carries_context(self):
        @bottle.route('/_error_feedback', method='POST')
        def collect_feedback():
            data = bottle.request.forms
            self.assertEqual('404', data.get('status'))
            self.assertIn('missing', data.get('url', ''))
            return 'thanks'
        result = self.urlopen(
            '/_error_feedback', method='POST',
            post='status=404&url=%2Fmissing&feedback=help')
        self.assertEqual(200, result['code'])
        self.assertEqual(b'thanks', result['body'])

    def test_saved_template_takes_effect_on_next_request(self):
        self.app.error_page_store.save(
            template='<p>custom {{status}} {{message}}</p>')
        result = self.urlopen('/does/not/exist')
        self.assertIn(b'custom 404', result['body'])

    def test_html_escaping_in_error_body(self):
        @bottle.route('/boom')
        def boom():
            raise bottle.HTTPError(500, '<img src=x>')
        result = self.urlopen('/boom')
        self.assertEqual(500, result['code'])
        self.assertNotIn(b'<img src=x>', result['body'])
        self.assertIn(b'&lt;img src=x&gt;', result['body'])

    def test_corrupt_file_does_not_white_screen(self):
        with open(self.page_path, 'w', encoding='utf-8') as handle:
            handle.write('{"title": "truncated')
        result = self.urlopen('/does/not/exist')
        self.assertEqual(404, result['code'])
        self.assertIn(b'<form', result['body'])

    def test_repeated_corruption_never_deadlocks(self):
        for _ in range(3):
            with open(self.page_path, 'w', encoding='utf-8') as handle:
                handle.write('{"broken": ')
            self.app.error_page_store.reset()
            result = self.urlopen('/does/not/exist')
            self.assertEqual(404, result['code'])
        quarantined = os.listdir(self.app.error_page_store.quarantine_dir)
        self.assertEqual(3, len([n for n in quarantined
                                 if n.endswith('.error-page')]))

    def test_legacy_file_keeps_working(self):
        with open(self.page_path, 'w', encoding='utf-8') as handle:
            handle.write('<p>legacy {{status}} page</p>')
        self.app.error_page_store.reset()
        result = self.urlopen('/does/not/exist')
        self.assertIn(b'legacy 404 page', result['body'])
