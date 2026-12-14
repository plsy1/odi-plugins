import importlib.util
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path

from kanojo_sdk import ActorWork, LibraryMatch, Page, SearchResult, WorkRef
from kanojo_sdk.manifest import Manifest
from kanojo_sdk.testing import FakeContext

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / 'batch-magnet'
package = types.ModuleType('batch_magnet_test')
package.__path__ = [str(SOURCE)]
sys.modules[package.__name__] = package
spec = importlib.util.spec_from_file_location('batch_magnet_test.main', SOURCE / 'main.py')
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
matcher = sys.modules['batch_magnet_test.matcher']
MANIFEST = json.loads((SOURCE / 'plugin.json').read_text())


class Task:
    task_id = 'test'

    def __init__(self):
        self.messages = []

    def check_cancelled(self):
        pass

    async def progress(self, value, message=''):
        self.messages.append((value, message))


class BatchMagnetMatcherTests(unittest.TestCase):
    def test_manifest_validates(self):
        parsed = Manifest.model_validate(MANIFEST)
        self.assertEqual(parsed.id, 'batch-magnet')
        self.assertEqual(parsed.ui['actor_entry']['field'], 'target')
        self.assertEqual(parsed.ui['works_entry']['field'], 'work_ids')

    def test_resolution_priority_and_keywords(self):
        rules = matcher.FilterRules.from_settings({
            'resolutions': ['4K', '1080P'],
            'required_keywords': ['SUB'],
            'any_keywords': ['CHS', 'CHT'],
            'excluded_keywords': ['VR'],
            'min_size_mb': 500,
            'max_size_mb': 10000,
            'min_seeders': 2,
        })
        candidates = [
            SearchResult(title='ITEM-001 4K SUB CHS VR', download_url='magnet:?xt=urn:btih:1', size=4000 * matcher.MB, seeders=20),
            SearchResult(title='ITEM-001 1080P SUB CHS', download_url='magnet:?xt=urn:btih:2', size=3000 * matcher.MB, seeders=50),
            SearchResult(title='ITEM-001 4K SUB CHT', download_url='magnet:?xt=urn:btih:3', size=6000 * matcher.MB, seeders=5),
            SearchResult(title='ITEM-001 4K SUB CHT', download_url='magnet:?xt=urn:btih:4', size=200 * matcher.MB, seeders=99),
        ]
        best, res = matcher.select_best_torrent(candidates, rules)
        self.assertIsNotNone(best)
        self.assertEqual(best.download_url, 'magnet:?xt=urn:btih:3')
        self.assertEqual(res, '4K')

    def test_is_solo_work(self):
        self.assertTrue(matcher.is_solo_work(['Alice']))
        self.assertTrue(matcher.is_solo_work(['Alice', 'Alice']))
        self.assertFalse(matcher.is_solo_work(['Alice', 'Bob']))
        self.assertFalse(matcher.is_solo_work([]))


class BatchMagnetPluginTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fake = FakeContext(
            fields=MANIFEST['settings']['fields'],
            settings={
                'resolutions': ['4K', '1080P'],
                'required_keywords': [],
                'any_keywords': [],
                'excluded_keywords': ['VR', '合集'],
                'min_size_mb': 500,
                'max_size_mb': 0,
                'min_seeders': 1,
                'request_delay_ms': 0,
            },
        )
        self.ctx = await self.fake.__aenter__()
        self.plugin = await self.ctx.start(module.Plugin())
        self.task = Task()

    async def asyncTearDown(self):
        await self.fake.__aexit__(None, None, None)

    async def test_collect_filters_solo_library_and_resolves_torrent(self):
        pages = {
            1: [
                ActorWork(work_id='DEMO-001', title='Solo 1', release_date='2025-05-01', actors=['TargetA']),
                ActorWork(work_id='DEMO-002', title='Group work', release_date='2025-04-01', actors=['TargetA', 'TargetB']),
                ActorWork(work_id='DEMO-003', title='Solo VR Edition', release_date='2025-03-01', actors=['TargetA']),
                ActorWork(work_id='DEMO-004', title='Already in lib', release_date='2025-02-01', actors=['TargetA']),
            ],
            2: [
                ActorWork(work_id='DEMO-005', title='Solo 2', release_date='2025-01-01', actors=['TargetA']),
            ],
            3: [],
        }
        self.ctx.metadata.actor_works.side_effect = lambda name, page=1: pages.get(page, [])
        self.ctx.library.lookup.side_effect = lambda refs: [
            LibraryMatch(work_ref=ref, exists=(ref.work_id == 'DEMO-004'), observed_at='2026-01-01T00:00:00Z')
            for ref in refs
        ]

        async def fake_search(query):
            if query == 'DEMO-001':
                return Page([
                    SearchResult(title='DEMO-001 1080P', download_url='magnet:?xt=urn:btih:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', size=2000 * matcher.MB, seeders=10),
                ], None, False)
            if query == 'DEMO-005':
                return Page([
                    SearchResult(title='DEMO-005 4K', download_url='https://indexer.example/download/5.torrent', size=5000 * matcher.MB, seeders=4),
                ], None, False)
            return Page([], None, False)

        self.ctx.search.search.side_effect = fake_search
        self.ctx.search.resolve_magnet.return_value = 'magnet:?xt=urn:btih:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb'

        summary = await self.plugin.collect(self.task, {
            'target': 'TargetA',
            'solo_only': True,
            'skip_in_library': True,
            'skip_matched': True,
            'start_page': 1,
            'end_page': 5,
        })

        self.assertEqual(summary['total'], 5)
        self.assertEqual(summary['skipped_non_solo'], 1)
        self.assertEqual(summary['skipped_excluded'], 1)
        self.assertEqual(summary['skipped_library'], 1)
        self.assertEqual(summary['checked'], 2)
        self.assertEqual(summary['matched'], 2)

        routes = {r.path: r.endpoint for r in self.ctx.router.routes}
        listed = await routes['/results']()
        self.assertEqual(len(listed['items']), 2)
        by_id = {item['work_id']: item for item in listed['items']}
        self.assertIn('DEMO-001', by_id)
        self.assertEqual(by_id['DEMO-005']['magnet'], 'magnet:?xt=urn:btih:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb')

        # Re-running with skip_matched=True skips already matched items
        self.ctx.search.search.reset_mock()
        rerun = await self.plugin.collect(self.task, {
            'target': 'TargetA',
            'solo_only': True,
            'skip_in_library': True,
            'skip_matched': True,
            'start_page': 1,
            'end_page': 2,
        })
        self.assertEqual(rerun['skipped_existing'], 2)
        self.assertEqual(rerun['checked'], 0)
        self.ctx.search.search.assert_not_called()

        exported = await routes['/export']()
        self.assertEqual(exported['count'], 2)
        self.assertIn('aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', exported['copy_text'])
        self.assertIn('bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb', exported['copy_text'])

        await routes['/clear']()
        after_clear = await routes['/results']()
        self.assertEqual(after_clear['items'], [])

    async def test_page_range_and_failed_items_are_recorded_with_reason(self):
        pages = {
            1: [ActorWork(work_id='DEMO-P1', title='Page 1', actors=['TargetA'])],
            2: [
                ActorWork(work_id='DEMO-MISS', title='No match', actors=['TargetA']),
                ActorWork(work_id='DEMO-ERR', title='Search err', actors=['TargetA']),
            ],
        }
        self.ctx.metadata.actor_works.side_effect = lambda name, page=1: pages.get(page, [])

        async def fake_search(query):
            if query == 'DEMO-MISS':
                return Page([SearchResult(title='DEMO-MISS 720P', download_url='magnet:?xt=urn:btih:1', size=100 * matcher.MB, seeders=0)], None, False)
            raise RuntimeError('prowlarr timeout')

        self.ctx.search.search.side_effect = fake_search
        summary = await self.plugin.collect(self.task, {
            'target': 'TargetA',
            'solo_only': True,
            'skip_in_library': False,
            'skip_matched': True,
            'start_page': 2,
            'end_page': 2,
        })
        self.assertEqual(summary['total'], 2)
        self.assertEqual(summary['unmatched'], 1)
        self.assertEqual(summary['failed_search'], 1)

        routes = {r.path: r.endpoint for r in self.ctx.router.routes}
        listed = await routes['/results']()
        by_id = {item['work_id']: item for item in listed['items']}
        self.assertNotIn('DEMO-P1', by_id)
        self.assertEqual(by_id['DEMO-MISS']['status'], '无符合规则')
        self.assertIn('体积过小 1', by_id['DEMO-MISS']['reason'])
        self.assertEqual(by_id['DEMO-ERR']['status'], '检索失败')
        self.assertIn('prowlarr timeout', by_id['DEMO-ERR']['reason'])

        exported = await routes['/export']()
        self.assertEqual(exported['count'], 0)

        # Add one matched item and verify view filters
        await self.ctx.store.put('results', 'DEMO-OK', {
            'work_id': 'DEMO-OK', 'magnet': 'magnet:?xt=urn:btih:dddddddddddddddddddddddddddddddddddddddd',
            'status': '已匹配', 'reason': '',
        })
        await routes['/filter/{mode}']('matched')
        only_matched = await routes['/results']()
        self.assertEqual([i['work_id'] for i in only_matched['items']], ['DEMO-OK'])

        await routes['/filter/{mode}']('failed')
        only_failed = await routes['/results']()
        self.assertEqual(sorted(i['work_id'] for i in only_failed['items']), ['DEMO-ERR', 'DEMO-MISS'])

        await routes['/filter/{mode}']('all')
        all_items = await routes['/results']()
        self.assertEqual(len(all_items['items']), 3)

    async def test_collect_works_filters_library_and_matches(self):
        self.ctx.library.lookup.side_effect = lambda refs: [
            LibraryMatch(work_ref=ref, exists=(ref.work_id == 'DEMO-002'), observed_at='2026-01-01T00:00:00Z')
            for ref in refs
        ]
        self.ctx.search.search.return_value = Page([
            SearchResult(title='DEMO-001 4K', download_url='magnet:?xt=urn:btih:cccccccccccccccccccccccccccccccccccccccc', size=4000 * matcher.MB, seeders=8),
        ], None, False)

        summary = await self.plugin.collect_works(self.task, {
            'work_ids': ['DEMO-001', 'DEMO-002'],
            'skip_in_library': True,
        })
        self.assertEqual(summary['total'], 2)
        self.assertEqual(summary['skipped_library'], 1)
        self.assertEqual(summary['checked'], 1)
        self.assertEqual(summary['matched'], 1)

    def test_package_sdk_builds_batch_magnet_archive(self):
        sys.path.insert(0, str(ROOT / 'tools'))
        try:
            import package_sdk
            with tempfile.TemporaryDirectory() as tmp:
                archive, entry = package_sdk.package('batch-magnet', output=tmp)
                self.assertTrue(archive.exists())
                self.assertEqual(entry['id'], 'batch-magnet')
                self.assertEqual(entry['releases'][0]['requires_host'], '>=1.2.7,<2')
        finally:
            sys.path.remove(str(ROOT / 'tools'))
