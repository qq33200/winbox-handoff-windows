# 本文件只提供通用技术实现：造铲子，不评判用它挖什么。
# 不因名称、标题、描述等文字信息判定内容或用途；用途与判断权归使用者。
"""Public market/Spider contracts; synthetic SQLite and project-local sandboxes only."""
from contextlib import closing
import hashlib
import importlib.util
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest

HERE = Path(__file__).resolve().parent


def load_market():
    spec = importlib.util.spec_from_file_location('bitcomet_market', HERE / 'bitcomet_market.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.Market


def database(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(str(path))) as db, db:
        db.execute('DROP TABLE IF EXISTS PeerShares')
        db.execute('CREATE TABLE PeerShares (hash CHAR(40) primary key asc,title TEXT not null,'
                   'size INT not null,category TEXT,createtime INT, added_time INT,'
                   'hash_v2 CHAR(64),torrent_format INT)')
        db.executemany('INSERT INTO PeerShares VALUES (?,?,?,?,?,?,?,?)', rows)


class MarketContract(unittest.TestCase):
    def setUp(self):
        # Each case gets its own sandbox under the project dir. No automatic
        # cleanup: this sandbox's bulk-delete guard calls sys.exit, which would
        # kill the runner mid-suite. Leftovers are swept by `python sweep.py`.
        self.root = Path(tempfile.mkdtemp(prefix='.market-test-', dir=HERE))
        self.source = self.root / '比特彗星 空格' / 'share' / 'peer_shares.db'
        self.index = self.root / 'winbox-data' / 'bitcomet-market.db'

    def test_sync_exposes_searchable_market_without_touching_source(self):
        database(self.source, [('A' * 40, '原创 测试样片', 2048, 'video', 12, 34, '', 1)])
        before = hashlib.sha256(self.source.read_bytes()).hexdigest()
        market = load_market()(self.source, self.index)
        self.assertEqual(market.sync()['state'], 'ready')
        page = market.query('原创 测试', page=1, sort='name')
        self.assertEqual(page['total'], 1)
        self.assertEqual(page['items'][0]['hash'], 'a' * 40)
        self.assertEqual(page['items'][0]['title'], '原创 测试样片')
        self.assertEqual(page['items'][0]['size'], 2048)
        self.assertEqual(hashlib.sha256(self.source.read_bytes()).hexdigest(), before)
        self.assertEqual([p.name for p in self.source.parent.iterdir()], ['peer_shares.db'])
        reopened = load_market()(self.source, self.index)
        self.assertEqual(reopened.query()['total'], 1)

    def test_missing_source_retains_index_and_stale_status_across_restart(self):
        database(self.source, [('b' * 40, '保留的原创样片', 99, 'video', 1, 2, '', 1)])
        market = load_market()(self.source, self.index)
        market.sync()
        self.source.rename(self.source.with_suffix('.offline'))
        self.assertEqual(market.sync()['state'], 'stale')
        reopened = load_market()(self.source, self.index)
        self.assertEqual(reopened.status()['state'], 'stale')
        self.assertEqual(reopened.query()['items'][0]['title'], '保留的原创样片')

    def test_spider_market_listing_search_and_sync_have_no_network_or_history_writes(self):
        database(self.source, [('c' * 40, '原创 动画测试', 1024, 'video', 1, 2, '', 1)])
        spec = importlib.util.spec_from_file_location('fixture_magnet', HERE / 'magnet.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        from unittest.mock import patch
        with patch.dict(os.environ, {key: str(self.root) for key in ('HOME', 'USERPROFILE', 'APPDATA', 'LOCALAPPDATA', 'TEMP', 'TMP')}), \
                patch.object(module.Spider, '_state_base', return_value=str(self.root)), \
                patch('urllib.request.OpenerDirector.open', side_effect=AssertionError('listing must not use network')):
            spider = module.Spider()
            spider.init({'bitcomet_db': str(self.source), 'market_index': str(self.index)})
            classes = spider.homeContent(False)['class']
            self.assertIn('market', [item['type_id'] for item in classes])
            spider.detailContent(['market.sync'])
            page = spider.categoryContent('market', '1', False, {})
            # First entry is the by-category folder; entries follow.
            self.assertEqual(page['list'][0]['vod_tag'], 'folder')
            listing = [row for row in page['list'] if row.get('vod_tag') != 'folder']
            self.assertEqual(len(listing), 1)
            self.assertEqual(listing[0]['vod_name'], '原创 动画测试')
            self.assertEqual(spider.searchContent('原创 动画', False)['total'], 1)
            self.assertEqual(spider.searchContent('bc:原创', False)['total'], 1)
            self.assertFalse((self.root / 'magnet-state.json').exists())
            # The existing playback public entry hands off a magnet, not a BC task.
            entry = [row for row in page['list'] if row.get('vod_tag') != 'folder'][0]
            result = spider.playerContent('磁力', entry['vod_id'], [])
            self.assertIn('urn:btih:' + 'c' * 40, result['url'])
    def test_only_market_rows_are_selected_and_bad_rows_are_skipped(self):
        good = 'd' * 40
        database(self.source, [
            ('not-a-hash', '坏行 无哈希', 1, 'video', 1, 1, '', 1),
            (good.upper(), '好行 大写哈希', 10, 'video', 1, 2, '', 1),
            (good, '重复 同哈希不同大小写', 11, 'video', 1, 3, '', 1),
            ('e' * 40, '', 12, 'video', 1, 4, '', 1),
            ('f' * 40, '坏行 负大小', -5, 'video', 1, 5, '', 1),
        ])
        market = load_market()(self.source, self.index)
        status = market.sync()
        self.assertEqual(status['state'], 'ready')
        page = market.query()
        self.assertEqual([row['hash'] for row in page['items']], [good])
        self.assertEqual(page['items'][0]['size'], 10)
        # 4 条坏行被跳过；大小写不同的同哈希只算重复，不算 bad row。
        self.assertEqual(status['skipped'], 3)

    def test_rejects_history_and_share_lists_as_market_source(self):
        for other in ('my_shares.db', 'torrents.db', 'Downloads.xml'):
            path = self.root / 'other' / other
            database(path, [('a' * 40, '不该被当成市场', 1, 'video', 1, 1, '', 1)])
            market = load_market()(path, self.index)
            self.assertEqual(market.sync()['state'], 'error')
            self.assertEqual(market.query()['total'], 0)

    def test_index_cannot_be_written_inside_bitcomet_source_directory(self):
        self.source.parent.mkdir(parents=True, exist_ok=True)
        self.assertRaises(ValueError, load_market(), self.source, self.source.parent / 'index.db')
        # Once the folder really looks like a BitComet install, the whole tree is protected.
        (self.source.parent.parent / 'BitComet_x64.exe').write_bytes(b'fixture')
        self.assertRaises(ValueError, load_market(), self.source, self.source.parent.parent / 'index.db')
        load_market()(self.source, self.root / 'winbox' / 'index.db')

    def test_paging_and_sorting_are_stable_and_bounded(self):
        rows = [('%04x' % i * 10, '样片 %03d' % i, i * 10, 'video', i, i, '', 1) for i in range(45)]
        database(self.source, rows)
        market = load_market()(self.source, self.index)
        market.sync()
        first = market.query(page=1, sort='size')
        second = market.query(page=2, sort='size')
        self.assertEqual((first['total'], first['pagecount'], len(first['items'])), (45, 2, 40))
        self.assertEqual([row['size'] for row in second['items']], list(range(40, -10, -10)))
        self.assertEqual(first['items'][0]['size'], 440)
        # Page far beyond the end clamps to the last real page, not an empty list or a huge OFFSET.
        far = market.query(page=999)
        self.assertEqual(far['page'], 2)
        self.assertEqual([row['size'] for row in far['items']], list(range(40, -10, -10)))
        self.assertEqual(market.query(page=0)['page'], 1)

    def test_query_uses_literal_input_and_injection_style_keywords_are_harmless(self):
        database(self.source, [('a' * 40, "样片 ' OR 1=1 --", 5, 'video', 1, 1, '', 1),
                               ('b' * 40, '另一样片', 6, 'video', 1, 2, '', 1)])
        market = load_market()(self.source, self.index)
        market.sync()
        self.assertEqual(market.query("' OR 1=1 --")['total'], 1)
        self.assertEqual(market.query()['total'], 2)

    def test_titles_with_quotes_and_filters_stay_plain_text(self):
        database(self.source, [('a' * 40, '样片 & <script>alert(1)</script>', 5, 'video', 1, 1, '', 1)])
        market = load_market()(self.source, self.index)
        market.sync()
        item = market.query()['items'][0]
        self.assertEqual(item['title'], '样片 & <script>alert(1)</script>')
        self.assertTrue(item['magnet'].startswith('magnet:?xt=urn:btih:aaaa'))
        self.assertIn('dn=', item['magnet'])

    def test_empty_market_does_not_erase_previous_good_index(self):
        database(self.source, [('a' * 40, '旧的好数据', 5, 'video', 1, 1, '', 1)])
        market = load_market()(self.source, self.index)
        market.sync()
        database(self.source, [('bad', '', 1, '', 1, 1, '', 1)])
        status = market.sync()
        self.assertEqual(status['state'], 'stale')
        self.assertEqual(status['count'], 1)
        self.assertEqual(market.query()['items'][0]['title'], '旧的好数据')
    def test_sync_stays_consistent_while_bitcomet_keeps_writing(self):
        source = self.source
        database(source, [('a' * 40, '基线样片', 10, 'video', 1, 1, '', 1)])
        with closing(sqlite3.connect(str(source))) as db, db:
            db.execute('PRAGMA journal_mode=WAL')
        stop = []
        import threading
        import time

        def writer():
            conn = sqlite3.connect(str(source), timeout=5)
            index = 100
            while not stop:
                try:
                    conn.execute('INSERT INTO PeerShares VALUES (?,?,?,?,?,?,?,?)',
                                 ('%040x' % index, '新增 %d' % index, 10, 'video', 1, index, '', 1))
                    conn.commit()
                    index += 1
                except sqlite3.Error:
                    pass
                time.sleep(0.01)
            conn.close()

        thread = threading.Thread(target=writer)
        thread.start()
        try:
            time.sleep(0.2)
            totals = []
            for _ in range(8):
                status = load_market()(source, self.index).sync()
                self.assertEqual(status['state'], 'ready')
                totals.append(status['count'])
                time.sleep(0.05)
        finally:
            stop.append(True)
            thread.join()
        # Every snapshot saw at least the baseline; growth is monotonic, never a torn read.
        self.assertGreaterEqual(min(totals), 1)
        self.assertEqual(totals, sorted(totals))

    def test_spider_import_market_hands_off_to_existing_playback(self):
        database(self.source, [('c' * 40, '市场 交接样片', 4096, 'video', 1, 2, '', 1)])
        spec = importlib.util.spec_from_file_location('fixture_magnet_ui', HERE / 'magnet.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        from unittest.mock import patch
        with patch.object(module.Spider, '_state_base', return_value=str(self.root)):
            spider = module.Spider()
            spider.init({'bitcomet_db': str(self.source), 'market_index': str(self.index)})
            spider.detailContent(['market.sync'])
            page = spider.categoryContent('market', '1', False, {})
            item = [row for row in page['list'] if row.get('vod_tag') != 'folder'][0]
            self.assertEqual(item['vod_remarks'], 'BitComet · 4 KB')
            self.assertIn('条目不保证有做种者', item['vod_content'])
            detail = spider.detailContent([item['vod_id']])['list'][0]
            self.assertEqual(detail['vod_play_from'], '磁力')
            self.assertIn('urn:btih:' + 'c' * 40, detail['vod_play_url'])

    def test_sync_report_shows_outcome_without_exposing_private_paths(self):
        database(self.source, [('a' * 40, '私密名字不该出现在同步提示', 10, 'video', 1, 1, '', 1)])
        spec = importlib.util.spec_from_file_location('fixture_magnet_sync', HERE / 'magnet.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        from unittest.mock import patch
        with patch.object(module.Spider, '_state_base', return_value=str(self.root)):
            spider = module.Spider()
            spider.init({'bitcomet_db': str(self.source), 'market_index': str(self.index)})
            ok = spider.detailContent(['market.sync'])['list'][0]
            self.assertIn('已同步 1 条', ok['vod_name'])
            self.assertNotIn(str(self.root), str(ok))
            (self.source).rename(self.source.with_suffix('.gone'))
            bad = spider.detailContent(['market.sync'])['list'][0]
            self.assertIn('保留上次 1 条', bad['vod_name'])
            self.assertNotIn('peer_shares', str(bad))
            self.assertNotIn(str(self.root), str(bad))
    def test_interrupted_sync_keeps_previous_index_intact(self):
        database(self.source, [('a' * 40, '第一批 稳定数据', 10, 'video', 1, 1, '', 1)])
        market = load_market()(self.source, self.index)
        market.sync()
        self.assertEqual(market.query()['total'], 1)

        # Second batch is over budget: abort mid-way, after the source was read.
        database(self.source, [('%040x' % i, '第二批 %d' % i, 10, 'video', 1, i, '', 1) for i in range(50)])
        tight = load_market()(self.source, self.index)
        tight.TIMEOUT_SECONDS = 0
        status = tight.sync()
        self.assertEqual(status['state'], 'stale')

        after = load_market()(self.source, self.index)
        self.assertEqual(after.query()['total'], 1)
        self.assertEqual(after.query()['items'][0]['title'], '第一批 稳定数据')
        self.assertEqual(after.status()['count'], 1)

    def test_no_shadow_table_survives_a_failed_sync(self):
        database(self.source, [('a' * 40, '样片', 10, 'video', 1, 1, '', 1)])
        market = load_market()(self.source, self.index)
        market.sync()
        database(self.source, [('bad', '', 1, '', 1, 1, '', 1)])
        market.sync()
        with closing(sqlite3.connect(str(self.index))) as db:
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertNotIn('items_next', tables)
    def test_keyword_search_keeps_channel_results_behind_market_hits(self):
        database(self.source, [('c' * 40, '共同关键词 市场条目', 10, 'video', 1, 2, '', 1)])
        spec = importlib.util.spec_from_file_location('fixture_magnet_mix', HERE / 'magnet.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        from unittest.mock import patch
        with patch.object(module.Spider, '_state_base', return_value=str(self.root)), \
                patch.object(module.Spider, '_all_import_items',
                             return_value=[{'vod_id': 'm.x', 'vod_name': '共同关键词 频道条目',
                                            'vod_pic': '', 'vod_remarks': 'TG',
                                            'vod_content': '共同关键词'}]), \
                patch.object(module, '_app_resolve', side_effect=AssertionError('no resolve')):
            spider = module.Spider()
            spider.init({'bitcomet_db': str(self.source), 'market_index': str(self.index)})
            spider.detailContent(['market.sync'])
            page = spider.searchContent('共同关键词', False)
            self.assertEqual(page['total'], 2)
            self.assertEqual([row['vod_name'] for row in page['list']],
                             ['共同关键词 市场条目', '共同关键词 频道条目'])
            # `bc:` must not fall back to channel sites: it is the market-only escape hatch.
            only = spider.searchContent('bc:共同关键词', False)
            self.assertEqual(only['total'], 1)
            self.assertEqual(only['list'][0]['vod_name'], '共同关键词 市场条目')
    def test_empty_source_clears_index_because_bitcomet_can_purge_on_exit(self):
        database(self.source, [('a' * 40, '将被清空的市场条目', 10, 'video', 1, 1, '', 1)])
        market = load_market()(self.source, self.index)
        market.sync()
        self.assertEqual(market.query()['total'], 1)
        # Legitimate empty market (BitComet's "clear collection at exit" option).
        database(self.source, [])
        status = market.sync()
        self.assertEqual(status['state'], 'ready')
        self.assertEqual(status['count'], 0)
        self.assertEqual(market.query()['total'], 0)

    def test_all_invalid_rows_are_treated_as_format_change(self):
        database(self.source, [('a' * 40, '旧的好数据', 5, 'video', 1, 1, '', 1)])
        market = load_market()(self.source, self.index)
        market.sync()
        database(self.source, [('bad', '', 1, '', 1, 1, '', 1),
                               ('also-bad', 'no hash', 1, '', 1, 2, '', 1)])
        status = market.sync()
        self.assertEqual(status['state'], 'stale')
        self.assertEqual(status['count'], 1)
        self.assertEqual(market.query()['items'][0]['title'], '旧的好数据')
    def test_adapter_is_importable_from_its_own_folder_not_the_cwd(self):
        """The py runner adds only the script dir to sys.path; cwd is Win-Box's."""
        import shutil
        import sys
        deploy = self.root / 'deployed'
        deploy.mkdir(parents=True, exist_ok=True)
        shutil.copy(HERE / 'magnet.py', deploy / 'magnet.py')
        shutil.copy(HERE / 'bitcomet_market.py', deploy / 'bitcomet_market.py')
        share = self.root / 'BitComet' / 'share'
        share.mkdir(parents=True, exist_ok=True)
        database(share / 'peer_shares.db', [('a' * 40, '部署布局样片', 10, 'video', 1, 1, '', 1)])
        saved_path, saved_cwd = list(sys.path), os.getcwd()
        try:
            os.chdir(str(self.root))
            sys.path[:] = [entry for entry in sys.path if str(HERE) not in entry]
            spec = importlib.util.spec_from_file_location('deployed_magnet', deploy / 'magnet.py')
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            spider = module.Spider()
            spider.init({'bitcomet_db': str(share / 'peer_shares.db'),
                         'market_index': str(self.root / 'winbox' / 'idx.db')})
            self.assertIsNotNone(spider.market, spider.market_error)
            self.assertIn('market', [c['type_id'] for c in spider.homeContent(False)['class']])
            self.assertIn('已同步 1 条', spider.detailContent(['market.sync'])['list'][0]['vod_name'])
        finally:
            sys.path[:] = saved_path
            os.chdir(saved_cwd)
    def test_legacy_host_without_cache_keeps_one_honest_resource_entry(self):
        spec = importlib.util.spec_from_file_location('fixture_legacy_magnet', HERE / 'magnet.py')
        module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
        from unittest.mock import patch
        magnet = 'magnet:?xt=urn:btih:' + 'a' * 40
        with patch.object(module.Spider, '_state_base', return_value=str(self.root)), \
                patch.dict(os.environ, {'WINBOX_BT_TOKEN': ''}), \
                patch.object(module, '_cached_torrent_files', return_value=[]):
            spider = module.Spider(); spider.init({})
            detail = spider.detailContent(['m.' + module._b64e(magnet)])['list'][0]
            self.assertIn(magnet, detail['vod_play_url'])
            self.assertNotIn('点哪集就只下哪个', detail['vod_content'])

    def test_legacy_host_multivideo_does_not_advertise_fake_episode_selection(self):
        spec = importlib.util.spec_from_file_location('fixture_legacy_multivideo', HERE / 'magnet.py')
        module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
        from unittest.mock import patch
        magnet = 'magnet:?xt=urn:btih:' + 'a' * 40
        with patch.object(module.Spider, '_state_base', return_value=str(self.root)), \
                patch.dict(os.environ, {'WINBOX_BT_TOKEN': ''}), \
                patch.object(module, '_cached_torrent_files', return_value=[('E02.mp4', 200), ('E01.mp4', 100)]):
            spider = module.Spider(); spider.init({})
            detail = spider.detailContent(['m.' + module._b64e(magnet)])['list'][0]
            self.assertEqual(detail['vod_play_url'].count('$'), 1)
            self.assertIn('宿主', detail['vod_content'])
            self.assertNotIn('点哪集就只下哪个', detail['vod_content'])

    def test_host_inventory_keeps_original_file_identity_after_natural_sort(self):
        spec = importlib.util.spec_from_file_location('fixture_exact_magnet', HERE / 'magnet.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        from unittest.mock import patch
        magnet = 'magnet:?xt=urn:btih:' + 'a' * 40
        inventory = {'ok': True, 'ready': True, 'status': 'ready', 'infoHash': 'a' * 40, 'name': 'Season',
                     'files': [{'index': 1, 'path': 'Season/sub.srt', 'length': 10},
                               {'index': 2, 'path': 'Season/E02.mp4', 'length': 2000},
                               {'index': 3, 'path': 'Season/E01.mp4', 'length': 100}]}
        with patch.object(module.Spider, '_state_base', return_value=str(self.root)), \
                patch.dict(os.environ, {'WINBOX_BT_TOKEN': 'fixture-only'}), \
                patch.object(module, '_app_capabilities', return_value={'version': 1, 'exactFile': True}), \
                patch.object(module, '_app_resolve', return_value=inventory), \
                patch.object(module, '_bt_cache_dirs', side_effect=AssertionError('host cache scan forbidden')):
            spider = module.Spider(); spider.init({})
            detail = spider.detailContent(['m.' + module._b64e(magnet)])['list'][0]
            episodes = detail['vod_play_url'].split('#')
            self.assertEqual([episode.split('$')[0] for episode in episodes], ['E01', 'E02'])
            first = spider.playerContent('磁力', episodes[0].split('$')[1], [])
            self.assertEqual(first['url'], '')
            self.assertEqual(first['bt']['file'], {'index': 3, 'path': 'Season/E01.mp4', 'length': 100})
            self.assertEqual(first['bt']['resource']['infoHash'], 'a' * 40)

    def test_default_sort_has_an_index_and_orders_newest_first(self):
        rows = [('a' * 40, '先加入', 1, 'video', 5, 100, '', 1),
                ('b' * 40, '后加入', 1, 'video', 5, 300, '', 1),
                ('c' * 40, '中间', 1, 'video', 5, 200, '', 1)]
        database(self.source, rows)
        market = load_market()(self.source, self.index)
        market.sync()
        self.assertEqual([row['title'] for row in market.query()['items']], ['后加入', '中间', '先加入'])
        with closing(sqlite3.connect(str(self.index))) as db:
            names = {row[0] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='items'")}
        self.assertIn('items_added', names)

    def test_resync_keeps_exactly_one_sort_index(self):
        database(self.source, [('a' * 40, '样片', 1, 'video', 1, 1, '', 1)])
        market = load_market()(self.source, self.index)
        for _ in range(3):
            market.sync()
        with closing(sqlite3.connect(str(self.index))) as db:
            # `sqlite_autoindex_items_1` is the primary key; ours is the sort index.
            names = [row[0] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='items' "
                "AND name NOT LIKE 'sqlite_autoindex%'")]
        self.assertEqual(names, ['items_added'])
    def test_category_filter_lists_only_that_category(self):
        database(self.source, [('a' * 40, '视频样片', 1, 'video', 1, 3, '', 1),
                               ('b' * 40, '音乐样片', 1, 'music', 1, 2, '', 1),
                               ('c' * 40, '图片样片', 1, 'picture', 1, 1, '', 1),
                               ('d' * 40, '无分类样片', 1, None, 1, 4, '', 1)])
        market = load_market()(self.source, self.index)
        market.sync()
        self.assertEqual(market.query(category='music')['total'], 1)
        self.assertEqual(market.query(category='music')['items'][0]['title'], '音乐样片')
        self.assertEqual(market.query(category='nope')['total'], 0)
        # Empty category means "no filter", not "rows with NULL category".
        self.assertEqual(market.query()['total'], 4)
        self.assertEqual(market.query(category='')['total'], 4)
    def test_market_category_offers_a_folder_to_browse_by_category(self):
        database(self.source, [('a' * 40, '视频样片', 1, 'video', 1, 3, '', 1),
                               ('b' * 40, '音乐样片', 1, 'music', 1, 2, '', 1)])
        spec = importlib.util.spec_from_file_location('fixture_magnet_cat', HERE / 'magnet.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        from unittest.mock import patch
        with patch.object(module.Spider, '_state_base', return_value=str(self.root)):
            spider = module.Spider()
            spider.init({'bitcomet_db': str(self.source), 'market_index': str(self.index)})
            spider.detailContent(['market.sync'])
            # The market category starts with a folder entry leading to per-category lists.
            page = spider.categoryContent('market', '1', False, {})
            self.assertEqual(page['list'][0]['vod_tag'], 'folder')
            self.assertEqual(page['list'][0]['vod_id'], 'market.cats')
            # The folder lists each category with its count, and drilling in filters.
            cats = spider.categoryContent('market.cats', '1', False, {})
            by_name = {row['vod_name']: row for row in cats['list']}
            self.assertIn('音乐（1）', by_name)
            picked = spider.categoryContent(by_name['音乐（1）']['vod_id'], '1', False, {})
            self.assertEqual([row['vod_name'] for row in picked['list']], ['音乐样片'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
