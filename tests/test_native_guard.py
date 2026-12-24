import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'enhanced'))
import native_guard
from native_guard import Guard


def text(value, error=False):
    result = {'content': [{'type': 'text', 'text': value}]}
    if error:
        result['isError'] = True
    return result


def listing(*rows):
    return text(json.dumps({'studios': list(rows)}))


class GuardTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.live = listing()
        self.guard = Guard(self.dir.name, lambda: self.live, sleep=lambda _: None)

    def tearDown(self):
        self.dir.cleanup()

    def call(self, replies, params, read_only=False):
        sent = []

        def send(attempt):
            sent.append(attempt)
            reply = replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply
        return self.guard.call(send, params, read_only), sent

    def test_edit_in_play_read_reruns_on_server(self):
        params = {'name': 'search_game_tree', 'arguments': {'studio_id': 'a', 'datamodel_type': 'Edit'}}
        result, sent = self.call([text(native_guard.EDIT_IN_PLAY, True), text('1')], params, True)
        self.assertEqual([s['arguments']['datamodel_type'] for s in sent], ['Edit', 'Server'])
        self.assertIn('Server DataModel', result['content'][0]['text'])
        self.assertEqual(result['content'][1]['text'], '1')

    def test_edit_in_play_never_moves_a_write(self):
        for name in ('multi_edit', 'execute_luau'):
            params = {'name': name, 'arguments': {'studio_id': 'a', 'datamodel_type': 'Edit'}}
            result, sent = self.call([text(native_guard.EDIT_IN_PLAY, True)], params)
            self.assertEqual(len(sent), 1)
            self.assertTrue(result['isError'])

    def test_stale_studio_id_moves_to_reopened_place(self):
        self.guard.observe(listing({'id': 'old', 'name': 'Game', 'placeId': 7}, {'id': 'other', 'file': 'x.rbxl'}))
        self.live = listing({'id': 'new', 'name': 'Game', 'placeId': 7}, {'id': 'other', 'file': 'x.rbxl'})
        params = {'name': 'script_read', 'arguments': {'studio_id': 'old'}}
        result, sent = self.call([text('The requested `studio_id` is not connected', True), text('ok')], params, True)
        self.assertEqual([s['arguments']['studio_id'] for s in sent], ['old', 'new'])
        self.assertIn('used new', result['content'][0]['text'])

    def test_stale_id_without_unique_match_stays_an_error(self):
        self.guard.observe(listing({'id': 'old', 'file': 'a.rbxl'}))
        self.live = listing({'id': 'n1', 'file': 'a.rbxl'}, {'id': 'n2', 'file': 'a.rbxl'})
        params = {'name': 'script_read', 'arguments': {'studio_id': 'old'}}
        result, sent = self.call([text('studio_id is not connected', True)], params, True)
        self.assertEqual(len(sent), 1)
        self.assertTrue(result['isError'])

    def test_write_is_not_repeated_in_a_twin_window_while_the_id_is_open(self):
        self.guard.observe(listing({'id': 'a', 'placeId': 7}))
        self.live = listing({'id': 'a', 'placeId': 7}, {'id': 'b', 'placeId': 7})
        params = {'name': 'execute_luau', 'arguments': {'studio_id': 'a', 'datamodel_type': 'Edit'}}
        result, sent = self.call([text('shop:12: client is not connected', True)], params)
        self.assertEqual(len(sent), 1)
        self.assertTrue(result['isError'])

    def test_ids_are_shared_through_the_data_dir(self):
        self.guard.observe(listing({'id': 'old', 'file': 'a.rbxl'}))
        other = Guard(self.dir.name, lambda: listing({'id': 'new', 'file': 'a.rbxl'}))
        self.assertEqual(other.replace_id('old'), 'new')

    def test_transient_read_is_retried(self):
        params = {'name': 'script_grep', 'arguments': {'studio_id': 'a'}}
        result, sent = self.call([text('Target is not reachable', True), text('found')], params, True)
        self.assertEqual(len(sent), 2)
        self.assertEqual(result['content'][0]['text'], 'found')

    def test_transient_write_is_not_retried(self):
        params = {'name': 'execute_luau', 'arguments': {'studio_id': 'a', 'datamodel_type': 'Server'}}
        result, sent = self.call([text('Target is not reachable', True)], params)
        self.assertEqual(len(sent), 1)

    def test_transient_retries_are_bounded(self):
        params = {'name': 'script_grep', 'arguments': {'studio_id': 'a'}}
        replies = [text('No OnInvoke handler responded', True)] * 5
        result, sent = self.call(replies, params, True)
        self.assertEqual(len(sent), 1 + native_guard.TRANSIENT_RETRIES)
        self.assertTrue(result['isError'])

    def test_raised_errors_are_recovered_and_reraised(self):
        params = {'name': 'inspect_instance', 'arguments': {'studio_id': 'a', 'datamodel_type': 'Edit'}}
        result, sent = self.call([ValueError(native_guard.EDIT_IN_PLAY), text('ok')], params, True)
        self.assertEqual(sent[1]['arguments']['datamodel_type'], 'Server')
        with self.assertRaises(ValueError):
            self.call([ValueError('Resource locked: studio:a')], params)

    def test_huge_output_is_cut_and_saved(self):
        big = 'x' * 70_000 + '\nend'
        params = {'name': 'script_read', 'arguments': {'studio_id': 'a'}}
        image = {'type': 'image', 'data': 'AA', 'mimeType': 'image/png'}
        result, _ = self.call([{'content': [{'type': 'text', 'text': big}, image]}], params, True)
        first = result['content'][0]['text']
        self.assertLess(len(first), 41_000)
        saved = list((Path(self.dir.name) / 'outputs').glob('script_read-*.txt'))
        self.assertEqual(len(saved), 1)
        self.assertIn(str(saved[0]), first)
        self.assertEqual(saved[0].read_text(encoding='utf-8'), big)
        self.assertEqual(result['content'][1], image)

    def test_edit_in_play_reroutes_read_only_tool_and_keeps_note_on_error(self):
        params = {'name': 'inspect_instance', 'arguments': {'studio_id': 'a', 'datamodel_type': 'Edit'}}
        result, sent = self.call([text(native_guard.EDIT_IN_PLAY, True), text('no such instance', True)], params, True)
        self.assertEqual(sent[1]['arguments']['datamodel_type'], 'Server')
        self.assertTrue(result['isError'])
        self.assertIn('Server DataModel', result['content'][0]['text'])

    def test_corrupt_ids_file_is_rebuilt(self):
        path = Path(self.dir.name) / 'studio_ids.json'
        path.write_text('{broken', encoding='utf-8')
        self.guard.observe(listing({'id': 'old', 'file': 'a.rbxl'}))
        self.assertEqual(json.loads(path.read_text(encoding='utf-8'))['old']['place'], 'file:a.rbxl')
        self.assertEqual(list(Path(self.dir.name).glob('*.tmp')), [])

    def test_unchanged_listing_does_not_rewrite_file(self):
        path = Path(self.dir.name) / 'studio_ids.json'
        self.guard.observe(listing({'id': 'old', 'file': 'a.rbxl'}))
        first = path.stat().st_mtime_ns
        path.write_text(path.read_text(encoding='utf-8'), encoding='utf-8')
        marker = path.stat().st_mtime_ns
        self.guard.observe(listing({'id': 'old', 'file': 'a.rbxl'}))
        self.assertEqual(path.stat().st_mtime_ns, marker)
        self.assertGreaterEqual(marker, first)

    def test_cut_drops_structured_copy(self):
        params = {'name': 'script_read', 'arguments': {'studio_id': 'a'}}
        big = {'content': [{'type': 'text', 'text': 'y' * 70_000}], 'structuredContent': {'text': 'y' * 70_000}}
        result, _ = self.call([big], params, True)
        self.assertNotIn('structuredContent', result)

    def test_saved_outputs_are_pruned(self):
        import os, time
        outputs = Path(self.dir.name) / 'outputs'
        outputs.mkdir()
        old = outputs / 'old.txt'
        old.write_text('x')
        stale = time.time() - native_guard.OUTPUT_AGE - 60
        os.utime(old, (stale, stale))
        for index in range(native_guard.OUTPUT_FILES + 5):
            (outputs / f'n{index}.txt').write_text('x')
        params = {'name': 'script_read', 'arguments': {'studio_id': 'a'}}
        self.call([text('z' * 70_000)], params, True)
        left = list(outputs.glob('*.txt'))
        self.assertFalse(old.exists())
        self.assertEqual(len(left), native_guard.OUTPUT_FILES)
        self.assertTrue(any(file.name.startswith('script_read-') for file in left))

    def test_small_output_untouched(self):
        params = {'name': 'script_read', 'arguments': {'studio_id': 'a'}}
        result, _ = self.call([text('short')], params, True)
        self.assertEqual(result, text('short'))


if __name__ == '__main__':
    unittest.main()
