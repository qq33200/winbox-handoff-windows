#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# 本文件只提供通用技术实现：造铲子，不评判用它挖什么。
# 不因名称、标题、描述等文字信息判定内容或用途；用途与判断权归使用者。
#
# 公开频道 PY 源回归：
#   · 通过 CatVod 公共接口 categoryContent / detailContent / playerContent / searchContent 验证
#   · 用合成公开页覆盖“播放器节点缺少 data-ratio”的真实分页失败路径
#   · 沙箱隔离：只使用临时目录保存 channels.json / cache，不访问用户真实文件
import importlib.util
import io
import json
import http.server
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from contextlib import contextmanager
from unittest import mock

SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'TG频道.py')


def _message_block(post, player):
    return (
        '<div class="tgme_widget_message_wrap js-widget_message_wrap" data-post="sample/%s">'
        '<div class="tgme_widget_message text_not_supported_wrap js-widget_message">'
        '<div class="tgme_widget_message_text">#sample 标题 %s</div>'
        '%s'
        '</div></div>'
    ) % (post, post, player)


def _player(post, with_ratio=True, direct=False):
    ratio = ' data-ratio="0.5625"' if with_ratio else ''
    media = ('<video src="https://media.example.test/%s.mp4"></video>' % post) if direct else (
        '<div class="message_media_not_supported_wrap">'
        '<div class="message_media_not_supported_label">Media is too big</div></div>'
    )
    return (
        '<a class="tgme_widget_message_video_player js-message_video_player"'
        ' href="https://t.me/sample/%s?single"%s>'
        '<i class="tgme_widget_message_video_thumb" style="background-image:url(\'https://img.example.test/%s.jpg\')"></i>'
        '<div class="tgme_widget_message_video_wrap" style="width:100px;padding-top:177.7778%%"></div>'
        '<time class="message_video_duration js-message_video_duration">00:12</time>%s</a>'
    ) % (post, ratio, post, media)


def _page_html(players, more_before=''):
    more = ('<a href="/s/sample?before=%s" class="tme_messages_more js-messages_more"'
            ' data-before="%s"></a>') % (more_before, more_before) if more_before else ''
    return ('<!doctype html><html><head><meta property="og:title" content="Sample Channel">'
            '</head><body><section class="tgme_channel_history js-message_history">%s%s</section>'
            '</body></html>') % (more, ''.join(players))


@contextmanager
def load_tg(name='tg_channel_test'):
    with tempfile.TemporaryDirectory(prefix='tg-channel-test-') as sandbox:
        env = dict(os.environ)
        env['TG_CHANNEL_DATA_DIR'] = sandbox
        state = {'channels': [{'url': 'https://t.me/sample'}], 'proxy': ''}
        with open(os.path.join(sandbox, 'channels.json'), 'w', encoding='utf-8') as fh:
            json.dump(state, fh, ensure_ascii=False)
        copied = os.path.join(sandbox, 'TG频道.py')
        shutil.copyfile(SRC, copied)
        spec = importlib.util.spec_from_file_location(name, copied)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        with mock.patch.dict(os.environ, env, clear=True):
            try:
                spec.loader.exec_module(mod)
                yield mod.Spider(), sandbox
            finally:
                sys.modules.pop(name, None)


class PublicChannelTests(unittest.TestCase):
    def test_pagination_survives_player_without_ratio(self):
        with load_tg() as (spider, _):
            spider.init('')
            pages = {
                'https://t.me/s/sample': _page_html([_message_block('1', _player('1'))], '100'),
                'https://t.me/s/sample?before=100': _page_html([
                    _message_block('2', _player('2', with_ratio=False, direct=True)),
                ]),
            }
            spider._fetch = lambda url: (200, url, pages[url].encode('utf-8'))

            first = spider.categoryContent('source:sample:all', 1, False, {})
            second = spider.categoryContent('source:sample:all', 2, False, {})
            result = {'list': first.get('list', []) + second.get('list', [])}

            names = [x.get('vod_name') for x in result.get('list', [])]
            self.assertNotIn('暂时无法完成', names, '第二页不应因缺少 data-ratio 整页失败')
            self.assertTrue(any('标题 2' in name for name in names), names)
            self.assertGreaterEqual(sum(1 for x in result.get('list', []) if x.get('vod_tag') == 'video'), 2)

            video_id = next(x['vod_id'] for x in result['list']
                            if x.get('vod_tag') == 'video' and '标题 2' in x.get('vod_name', ''))
            detail = spider.detailContent([video_id])['list'][0]
            self.assertEqual('Telegram', detail.get('vod_play_from'))
            play = spider.playerContent('Telegram', detail['vod_play_url'].split('$', 1)[1], [])
            self.assertEqual('https://media.example.test/2.mp4', play.get('url'))

    def test_search_can_add_public_channel(self):
        with load_tg('tg_channel_search_test') as (spider, _):
            spider.init('')
            result = spider.searchContent('https://t.me/another_sample', False, '1')
            ids = [x.get('vod_id') for x in result.get('list', [])]
            self.assertIn('source:another_sample:all', ids)

    def test_public_methods_are_available(self):
        with load_tg('tg_channel_methods_test') as (spider, _):
            for name in ('homeContent', 'homeVideoContent', 'categoryContent',
                         'detailContent', 'searchContent', 'playerContent', 'init'):
                self.assertTrue(hasattr(spider, name), name)

    def test_short_telegram_batch_fetches_next_page_before_returning_19_videos(self):
        with load_tg('tg_channel_waterfall_short_batch_test') as (spider, _):
            spider.init('')
            first_page = _page_html([
                _message_block(str(post), _player(str(post), direct=True))
                for post in range(120, 101, -1)
            ] + [_message_block('100', '')], '99')
            second_page = _page_html([_message_block('99', _player('99', direct=True))])
            pages = {
                'https://t.me/s/sample': first_page,
                'https://t.me/s/sample?before=99': second_page,
            }
            calls = []

            def fake_fetch(url):
                calls.append(url)
                return 200, url, pages[url].encode('utf-8')

            spider._fetch = fake_fetch
            result = spider.categoryContent('source:sample:all', 1, False, {})
            videos = [row for row in result.get('list', []) if row.get('vod_tag') == 'video']
            self.assertEqual(20, len(videos), '19 视频加一个文本帖时，首屏应继续补取下一页')
            self.assertEqual(['https://t.me/s/sample', 'https://t.me/s/sample?before=99'], calls)
            self.assertEqual(1, result.get('pagecount'), '读完唯一后续页后应关闭续页状态')

    def test_channel_category_returns_one_remote_page_per_catvod_page(self):
        with load_tg('tg_channel_waterfall_test') as (spider, _):
            spider.init('')
            pages = {
                'https://t.me/s/sample': _page_html([
                    _message_block('30', _player('30', direct=True)),
                ], '100'),
                'https://t.me/s/sample?before=100': _page_html([
                    _message_block('20', _player('20', direct=True)),
                ], '80'),
                'https://t.me/s/sample?before=80': _page_html([
                    _message_block('10', _player('10', direct=True)),
                ]),
            }
            calls = []

            def fake_fetch(url):
                calls.append(url)
                return 200, url, pages[url].encode('utf-8')

            spider._fetch = fake_fetch
            first = spider.categoryContent('source:sample:all', 1, False, {})
            self.assertEqual(['https://t.me/s/sample'], calls,
                             '首屏只应抓取一页 Telegram 公开网页')
            self.assertEqual(1, first.get('page'))
            self.assertEqual(2, first.get('pagecount'),
                             '有游标时即使首批不足 20 条也必须允许瀑布流续页')
            first_titles = [x.get('vod_name') for x in first.get('list', [])
                            if x.get('vod_tag') == 'video']
            self.assertEqual(['#sample 标题 30'], first_titles)

            mod = sys.modules[spider.__class__.__module__]
            second_worker = mod.Spider()
            second_worker.init('')
            second_worker._fetch = fake_fetch
            second = second_worker.categoryContent('source:sample:all', 2, False, {})
            self.assertEqual('https://t.me/s/sample?before=100', calls[-1],
                             '新 Python worker 应从持久缓存恢复上一页游标')
            self.assertEqual(2, second.get('page'))
            self.assertEqual(3, second.get('pagecount'))
            self.assertEqual(['#sample 标题 20'], [x.get('vod_name') for x in second.get('list', [])
                                                   if x.get('vod_tag') == 'video'])

            third = second_worker.categoryContent('source:sample:all', 3, False, {})
            self.assertEqual('https://t.me/s/sample?before=80', calls[-1])
            self.assertEqual(3, third.get('pagecount'), '末页应关闭自动续页')
            self.assertEqual(['#sample 标题 10'], [x.get('vod_name') for x in third.get('list', [])
                                                   if x.get('vod_tag') == 'video'])
            calls_before_cache_hit = len(calls)
            repeated = second_worker.categoryContent('source:sample:all', 2, False, {})
            self.assertEqual(calls_before_cache_hit, len(calls), '缓存期内翻回已加载页不应重新请求 Telegram')
            self.assertEqual(2, repeated.get('page'))

    def test_refresh_failure_preserves_cached_waterfall_page(self):
        with load_tg('tg_channel_waterfall_refresh_test') as (spider, _):
            spider.init('')
            old_page = _page_html([_message_block('30', _player('30', direct=True))], '100')
            spider._fetch = lambda url: (200, url, old_page.encode('utf-8'))
            loaded = spider.categoryContent('source:sample:all', 1, False, {})
            self.assertTrue(any('标题 30' in x.get('vod_name', '') for x in loaded['list']))

            spider._fetch = lambda url: (503, url, b'unavailable')
            failed = spider.detailContent(['tg.refresh.sample'])
            names = [x.get('vod_name') for x in failed['list']]
            self.assertTrue(any('标题 30' in name for name in names), names)
            self.assertIn('这一页读取失败', names)
            self.assertEqual(2, failed['pagecount'], '缓存页面的后续游标应在刷新失败时仍可继续')

    def test_waterfall_skips_overlapping_pages_until_new_video(self):
        with load_tg('tg_channel_waterfall_dedupe_test') as (spider, _):
            spider.init('')
            pages = {
                'https://t.me/s/sample': _page_html([
                    _message_block('50', _player('50', direct=True)),
                ], '100'),
                'https://t.me/s/sample?before=100': _page_html([
                    _message_block('50', _player('50', direct=True)),
                ], '80'),
                'https://t.me/s/sample?before=80': _page_html([
                    _message_block('40', _player('40', direct=True)),
                ]),
            }
            calls = []

            def fake_fetch(url):
                calls.append(url)
                return 200, url, pages[url].encode('utf-8')

            spider._fetch = fake_fetch
            spider.categoryContent('source:sample:all', 1, False, {})
            second = spider.categoryContent('source:sample:all', 2, False, {})
            videos = [x for x in second['list'] if x.get('vod_tag') == 'video']
            self.assertEqual(['#sample 标题 40'], [x.get('vod_name') for x in videos])
            self.assertEqual(['https://t.me/s/sample',
                              'https://t.me/s/sample?before=100',
                              'https://t.me/s/sample?before=80'], calls)
            self.assertEqual(2, second['pagecount'])

    def test_stale_page_cache_keeps_cursor_for_fast_next_page(self):
        with load_tg('tg_channel_waterfall_stale_cursor_test') as (spider, sandbox):
            spider.init('')
            first = _page_html([_message_block('30', _player('30', direct=True))], '100')
            spider._fetch = lambda url: (200, url, first.encode('utf-8'))
            spider.categoryContent('source:sample:all', 1, False, {})

            cache_path = os.path.join(sandbox, 'cache-v2.json')
            with open(cache_path, encoding='utf-8') as fh:
                cache = json.load(fh)
            key = next(k for k in cache if k.startswith('waterfall|sample|') and '|1|root' in k)
            cache[key]['time'] = time.time() - 700
            cache[key]['cursor_time'] = time.time()
            with open(cache_path, 'w', encoding='utf-8') as fh:
                json.dump(cache, fh)

            second = _page_html([_message_block('20', _player('20', direct=True))])
            calls = []

            def fake_fetch(url):
                calls.append(url)
                body = second if 'before=100' in url else first
                return 200, url, body.encode('utf-8')

            mod = sys.modules[spider.__class__.__module__]
            worker = mod.Spider()
            worker.init('')
            worker._fetch = fake_fetch
            result = worker.categoryContent('source:sample:all', 2, False, {})
            self.assertEqual(['https://t.me/s/sample?before=100'], calls,
                             '过期的视频页应保留短期游标，续页不必重抓全部历史')
            self.assertTrue(any('标题 20' in x.get('vod_name', '') for x in result['list']))

    def test_channel_tag_filter_is_exposed_and_applied_to_waterfall_pages(self):
        with load_tg('tg_channel_tag_filter_test') as (spider, _):
            spider.init('')
            spider._index_videos([{'id': 'v.known', 'source_id': 'sample', 'tags': ['news', 'sports'],
                                   'cached_at': time.time()}])
            home = spider.homeContent(False)
            channel = next(row for row in home['class'] if row['type_id'] == 'source:sample:all')
            self.assertEqual('tag', channel['filters'][0]['key'])
            self.assertEqual({'news', 'sports'}, {row['v'] for row in channel['filters'][0]['value']})

            pages = {
                'https://t.me/s/sample': _page_html([
                    _message_block('30', _player('30', direct=True)).replace('标题 30', '#sports 标题 30'),
                ], '100'),
                'https://t.me/s/sample?before=100': _page_html([
                    _message_block('20', _player('20', direct=True)).replace('标题 20', '#news 标题 20'),
                ]),
            }
            calls = []

            def fake_fetch(url):
                calls.append(url)
                return 200, url, pages[url].encode('utf-8')

            spider._fetch = fake_fetch
            result = spider.categoryContent('source:sample:all', 1, True, json.dumps({'tag': 'news'}))
            self.assertEqual(['https://t.me/s/sample', 'https://t.me/s/sample?before=100'], calls)
            videos = [x.get('vod_name') for x in result['list'] if x.get('vod_tag') == 'video']
            self.assertEqual(1, len(videos), videos)
            self.assertIn('#news', videos[0])
            self.assertIn('标题 20', videos[0])
            self.assertEqual(1, result['pagecount'])

    def test_waterfall_empty_batch_keeps_more_cursor_and_info_id(self):
        with load_tg('tg_channel_waterfall_empty_batch_test') as (spider, _):
            spider.init('')
            pages = {
                'https://t.me/s/sample': _page_html([_message_block('30', '')], '100'),
                'https://t.me/s/sample?before=100': _page_html([_message_block('20', '')], '80'),
                'https://t.me/s/sample?before=80': _page_html([
                    _message_block('10', _player('10', direct=True)),
                ]),
            }
            calls = []

            def fake_fetch(url):
                calls.append(url)
                return 200, url, pages[url].encode('utf-8')

            spider._fetch = fake_fetch
            empty = spider.categoryContent('source:sample:all', 1, False, {})
            self.assertEqual(2, empty['pagecount'])
            self.assertEqual(2, len(empty['list']))
            self.assertTrue(any(row['vod_id'].startswith('info.') for row in empty['list']))

            next_page = spider.categoryContent('source:sample:all', 2, False, {})
            self.assertEqual('https://t.me/s/sample?before=80', calls[-1])
            self.assertTrue(any(x.get('vod_tag') == 'video' for x in next_page['list']))

    def test_waterfall_skips_text_only_messages_to_find_video(self):
        with load_tg('tg_channel_waterfall_text_skip_test') as (spider, _):
            spider.init('')
            text_only = _page_html([_message_block('30', '')], '100')
            video_page = _page_html([_message_block('20', _player('20', direct=True))])
            calls = []

            def fake_fetch(url):
                calls.append(url)
                body = text_only if len(calls) == 1 else video_page
                return 200, url, body.encode('utf-8')

            spider._fetch = fake_fetch
            result = spider.categoryContent('source:sample:all', 1, False, {})
            videos = [x for x in result['list'] if x.get('vod_tag') == 'video']
            self.assertEqual(['#sample 标题 20'], [x.get('vod_name') for x in videos])
            self.assertEqual(['https://t.me/s/sample', 'https://t.me/s/sample?before=100'], calls)
            self.assertEqual(1, result['pagecount'])

    def test_waterfall_page_failure_keeps_retryable_page_number(self):
        with load_tg('tg_channel_waterfall_retry_test') as (spider, _):
            spider.init('')
            first = _page_html([_message_block('30', _player('30', direct=True))], '100')
            second = _page_html([_message_block('20', _player('20', direct=True))])
            attempts = []

            def fake_fetch(url):
                attempts.append(url)
                if 'before=100' not in url:
                    return 200, url, first.encode('utf-8')
                if len([x for x in attempts if 'before=100' in x]) == 1:
                    return 429, url, b'rate limited'
                return 200, url, second.encode('utf-8')

            spider._fetch = fake_fetch
            first_result = spider.categoryContent('source:sample:all', 1, False, {})
            self.assertEqual(2, first_result['pagecount'])
            failed = spider.categoryContent('source:sample:all', 2, False, {})
            self.assertEqual(2, failed['pagecount'], '失败页不能继续自动递归触发请求')
            self.assertIn('这一页读取失败', [x.get('vod_name') for x in failed['list']])
            retry_id = next(x['vod_id'] for x in failed['list'] if x.get('vod_name') == '↻ 重试这一页')

            retried = spider.detailContent([retry_id])
            self.assertEqual(2, retried['pagecount'])
            self.assertTrue(any(x.get('vod_tag') == 'video' and '标题 20' in x.get('vod_name', '')
                                for x in retried['list']), retried['list'])
            self.assertEqual(3, len(attempts))

    def test_fetch_retries_one_transient_network_failure(self):
        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

            def getcode(self):
                return 200

            def geturl(self):
                return 'https://t.me/s/sample'

            def read(self):
                return b'<html>ok</html>'

        calls = []

        def open_once(_request, timeout=None):
            calls.append(timeout)
            if len(calls) == 1:
                raise urllib.error.URLError('temporary handshake reset')
            return Response()

        with load_tg('tg_channel_retry_test') as (spider, _):
            spider.init('')
            spider._opener = mock.Mock()
            spider._opener.open.side_effect = open_once
            status, _, raw = spider._fetch('https://t.me/s/sample')
            self.assertEqual(200, status)
            self.assertEqual(b'<html>ok</html>', raw)
            self.assertEqual(2, len(calls))

    def test_winbox_proxy_config_is_used_when_ext_is_empty(self):
        with tempfile.TemporaryDirectory(prefix='tg-channel-proxy-test-') as sandbox:
            data_dir = os.path.join(sandbox, 'data')
            script_dir = os.path.join(data_dir, 'imports', 'py', 'sample-id')
            state_dir = os.path.join(sandbox, 'state')
            os.makedirs(script_dir)
            os.makedirs(state_dir)
            copied = os.path.join(script_dir, 'TG频道.py')
            shutil.copyfile(SRC, copied)
            with open(os.path.join(state_dir, 'channels.json'), 'w', encoding='utf-8') as fh:
                json.dump({'channels': [{'url': 'https://t.me/sample'}], 'proxy': ''}, fh)
            with open(os.path.join(data_dir, 'proxy.json'), 'w', encoding='utf-8') as fh:
                json.dump({'settings': json.dumps({'enabled': True, 'url': 'http://127.0.0.1:7890'})}, fh)

            env = dict(os.environ)
            for key in ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY',
                        'http_proxy', 'https_proxy', 'all_proxy', 'TG_CHANNEL_PROXY'):
                env.pop(key, None)
            env['TG_CHANNEL_DATA_DIR'] = state_dir
            spec = importlib.util.spec_from_file_location('tg_channel_proxy_test', copied)
            mod = importlib.util.module_from_spec(spec)
            with mock.patch.dict(os.environ, env, clear=True):
                spec.loader.exec_module(mod)
                spider = mod.Spider()
                spider.init('')
                self.assertEqual('http://127.0.0.1:7890', spider.proxy)

    def test_search_and_history_use_persisted_index(self):
        with load_tg('tg_channel_index_test') as (spider, sandbox):
            spider.init('')
            page = _page_html([_message_block('99', _player('99'))])
            spider._fetch = lambda url: (200, url, page.encode('utf-8'))
            spider.categoryContent('source:sample:all', 1, False, {})

            index_path = os.path.join(sandbox, 'index-v2.json')
            self.assertTrue(os.path.isfile(index_path), '浏览过的视频应写入持久索引')
            searched = spider.searchContent('标题 99', False, '1')
            self.assertTrue(any('标题 99' in x.get('vod_name', '')
                                for x in searched.get('list', [])), searched.get('list', []))
            history = spider.categoryContent('all:history', 1, False, {})
            self.assertTrue(any('标题 99' in x.get('vod_name', '')
                                for x in history.get('list', [])), history.get('list', []))

    def test_message_link_search_opens_single_post(self):
        with load_tg('tg_channel_post_test') as (spider, _):
            spider.init('')
            post_page = _page_html([_message_block('120', _player('120', direct=True))])
            spider._fetch = lambda url: (200, url, post_page.encode('utf-8'))

            found = spider.searchContent('https://t.me/sample/120', False, '1')
            post_card = next((x for x in found.get('list', [])
                              if x.get('vod_id', '').startswith('tg.post.')), None)
            self.assertIsNotNone(post_card, found.get('list', []))
            opened = spider.detailContent([post_card['vod_id']])['list']
            self.assertTrue(any('标题 120' in x.get('vod_name', '') for x in opened), opened)

    def test_update_channel_name_and_tags_persist(self):
        with load_tg('tg_channel_update_test') as (spider, sandbox):
            spider.init('')
            spider._update_channel('sample', '我的频道', ['tagA', 'tagB'])
            source = next(x for x in spider.sources if x['id'] == 'sample')
            self.assertEqual('我的频道', source['title'])
            self.assertIn('tagA', source['default_tags'])

            with open(os.path.join(sandbox, 'channels.json'), encoding='utf-8') as fh:
                state = json.load(fh)
            self.assertEqual('我的频道', state['channels'][0].get('name'))
            self.assertEqual(['tagA', 'tagB'], state['channels'][0].get('tags'))

    def test_channel_manager_import_export_merges_only_local_channels(self):
        with load_tg('tg_channel_import_export_test') as (spider, sandbox):
            spider.init('{"channels":[{"url":"https://t.me/configured"}]}')
            result = spider._import_channels({'version': 1, 'channels': [
                {'url': 'https://t.me/sample', 'name': '本机频道', 'tags': ['tagA', 'tagB']},
                {'url': 'https://t.me/other_sample', 'name': '新频道', 'tags': ['tagC']},
                {'url': 'https://t.me/configured', 'name': '不应覆盖', 'tags': ['locked']},
            ]})
            self.assertEqual({'added': 1, 'updated': 1, 'skipped': 1}, result)

            with open(os.path.join(sandbox, 'channels.json'), encoding='utf-8') as fh:
                state = json.load(fh)
            self.assertEqual(2, len(state['channels']))
            sample = next(row for row in state['channels'] if row['url'] == 'https://t.me/sample')
            self.assertEqual('本机频道', sample['name'])
            self.assertEqual(['tagA', 'tagB'], sample['tags'])
            exported = spider._export_channels()
            self.assertEqual(1, exported['version'])
            self.assertEqual({'https://t.me/sample', 'https://t.me/other_sample'},
                             {row['url'] for row in exported['channels']})

            before = json.loads(json.dumps(state))
            with self.assertRaises(ValueError):
                spider._import_channels({'channels': [
                    {'url': 'https://t.me/valid_sample'}, {'url': 'https://example.test/not-telegram'}
                ]})
            with open(os.path.join(sandbox, 'channels.json'), encoding='utf-8') as fh:
                self.assertEqual(before, json.load(fh), '无效导入应整体回滚，不得部分写入')

    def test_manager_import_export_http_routes(self):
        with load_tg('tg_channel_manager_http_test') as (spider, _):
            spider.init('')
            mod = sys.modules[spider.__class__.__module__]
            server = http.server.HTTPServer(('127.0.0.1', 0), mod._manager_handler(spider, 'test-token'))
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = 'http://127.0.0.1:%d/test-token/' % server.server_port
            try:
                with urllib.request.urlopen(base + 'export', timeout=2) as response:
                    exported = json.loads(response.read().decode('utf-8'))
                self.assertEqual(1, exported['version'])

                payload = {'payload': {'version': 1, 'channels': [
                    {'url': 'https://t.me/http_import_test', 'name': 'HTTP 导入', 'tags': ['api']}
                ]}}
                request = urllib.request.Request(base + 'import',
                                                 data=json.dumps(payload).encode('utf-8'),
                                                 headers={'Content-Type': 'application/json'}, method='POST')
                with urllib.request.urlopen(request, timeout=2) as response:
                    imported = json.loads(response.read().decode('utf-8'))
                self.assertEqual({'added': 1, 'updated': 0, 'skipped': 0}, imported['result'])
            finally:
                server.shutdown()
                thread.join(timeout=2)
                server.server_close()

    def test_clearing_channel_tags_updates_index_and_default_title(self):
        with load_tg('tg_channel_clear_metadata_test') as (spider, sandbox):
            spider.init('')
            spider._index_videos([{'id': 'v.1', 'source_id': 'sample', 'source_title': '旧名称',
                                   'tags': ['旧标签'], 'cached_at': 1}])
            spider._update_channel('sample', '', [])
            with open(os.path.join(sandbox, 'index-v2.json'), encoding='utf-8') as fh:
                video = json.load(fh)['videos']['v.1']
            self.assertEqual('@sample', video['source_title'])
            self.assertEqual([], video['tags'])

    def test_history_index_returns_all_persisted_videos(self):
        with load_tg('tg_index_all_test') as (spider, _):
            spider.init('')
            videos = [{'id': 'v.%d' % i, 'source_id': 'sample', 'cached_at': i} for i in range(150)]
            spider._index_videos(videos)
            self.assertEqual(150, len(spider._indexed_videos()))
            history = spider.categoryContent('all:history', 1, False, {})
            self.assertEqual(150, history['total'], '历史索引分页总数应包含全部持久化视频')
            self.assertEqual(4, history['pagecount'])

    def test_cached_videos_are_indexed_on_load(self):
        with load_tg('tg_index_cache_test') as (spider, sandbox):
            spider.init('')
            source = spider.sources[0]
            key = 'source|%s|%s|%d|%d|%s' % (source['id'], source['web_url'], spider.max_pages,
                                             spider.max_videos,
                                             'tagged' if spider.include_untagged else 'strict')
            video = {'id': 'v.cached', 'source_id': 'sample', 'cached_at': time.time()}
            spider._cache[key] = {'time': time.time(), 'videos': [video]}
            spider._load_source(source)
            with open(os.path.join(sandbox, 'index-v2.json'), encoding='utf-8') as fh:
                self.assertIn('v.cached', json.load(fh)['videos'])

    def test_message_link_uses_last_numeric_segment(self):
        with load_tg('tg_post_segments_test') as (spider, _):
            mod = sys.modules[spider.__class__.__module__]
            self.assertEqual('200', mod.parse_tg_link('https://t.me/sample/100/200')['post'])

    def test_index_writes_merge_across_stale_spider_instances(self):
        with load_tg('tg_index_merge_test') as (spider, sandbox):
            spider.init('')
            mod = sys.modules[spider.__class__.__module__]
            other = mod.Spider()
            other.init('')
            spider._index_videos([{'id': 'v.a', 'source_id': 'sample', 'cached_at': 1}])
            other._index_videos([{'id': 'v.b', 'source_id': 'sample', 'cached_at': 2}])
            with open(os.path.join(sandbox, 'index-v2.json'), encoding='utf-8') as fh:
                videos = json.load(fh)['videos']
            self.assertIn('v.a', videos)
            self.assertIn('v.b', videos)

    def test_post_refresh_button_bypasses_cache(self):
        with load_tg('tg_post_refresh_test') as (spider, _):
            spider.init('')
            old = _message_block('120', _player('120', direct=True)).replace('标题 120', '旧消息')
            new = _message_block('120', _player('120', direct=True)).replace('标题 120', '新消息')
            pages = [old.encode('utf-8'), new.encode('utf-8')]
            spider._fetch = lambda url: (200, url, pages.pop(0) if pages else new.encode('utf-8'))

            found = spider.searchContent('https://t.me/sample/120', False, '1')
            post_id = next(x['vod_id'] for x in found['list'] if x['vod_id'].startswith('tg.post.'))
            first = spider.detailContent([post_id])['list']
            self.assertTrue(any('旧消息' in x.get('vod_name', '') for x in first), first)

            refresh_id = 'tg.post.refresh.' + post_id[len('tg.post.'):]
            second = spider.detailContent([refresh_id])['list']
            self.assertTrue(any('新消息' in x.get('vod_name', '') for x in second), second)

    def test_channel_update_syncs_index_metadata(self):
        with load_tg('tg_update_sync_test') as (spider, sandbox):
            spider.init('')
            spider._index_videos([{'id': 'v.1', 'source_id': 'sample', 'source_title': '@sample',
                                   'tags': ['旧标签'], 'cached_at': 1}])
            spider._update_channel('sample', '新名称', ['新标签'])
            with open(os.path.join(sandbox, 'index-v2.json'), encoding='utf-8') as fh:
                video = json.load(fh)['videos']['v.1']
            self.assertEqual('新名称', video['source_title'])
            self.assertIn('新标签', video['tags'])

    def test_message_link_adds_channel_homepage_not_post_url(self):
        with load_tg('tg_add_post_home_test') as (spider, sandbox):
            spider.init('')
            spider._add_links('https://t.me/other_sample/120')
            with open(os.path.join(sandbox, 'channels.json'), encoding='utf-8') as fh:
                state = json.load(fh)
            self.assertEqual('https://t.me/other_sample', state['channels'][-1]['url'])

    def test_first_without_capture_group_returns_empty(self):
        with load_tg('tg_channel_first_test') as (spider, _):
            mod = sys.modules[spider.__class__.__module__]
            self.assertEqual('', mod._first('abc', 'abc'))

    def test_recent_videos_keep_first_page_when_later_page_fails(self):
        with load_tg('tg_channel_partial_recent_test') as (spider, _):
            spider.init('')
            first = _page_html([_message_block('1', _player('1'))], '100')

            def fake_fetch(url):
                if 'before=100' in url:
                    return 429, url, b'rate limited'
                return 200, url, first.encode('utf-8')

            spider._fetch = fake_fetch
            result = spider.categoryContent('all:videos', 1, False, {})
            names = [x.get('vod_name') for x in result.get('list', [])]
            self.assertTrue(any('标题 1' in name for name in names), names)
            self.assertIn('频道读取失败', names)

    def test_browse_channel_keeps_rows_when_older_page_fails(self):
        with load_tg('tg_channel_partial_browse_test') as (spider, _):
            spider.init('')
            first = _page_html([_message_block('1', _player('1'))], '100')

            def fake_fetch(url):
                if 'before=100' in url:
                    return 429, url, b'rate limited'
                return 200, url, first.encode('utf-8')

            spider._fetch = fake_fetch
            result = spider._browse_channel('sample')
            names = [x.get('vod_name') for x in result.get('list', [])]
            self.assertTrue(any('标题 1' in name for name in names), names)
            self.assertIn('部分内容读取失败', names)

    def test_player_refreshes_expiring_token_url(self):
        with load_tg('tg_channel_token_test') as (spider, sandbox):
            spider.init('')
            mod = sys.modules[spider.__class__.__module__]
            fresh = (
                '<a class="tgme_widget_message_video_player js-message_video_player"'
                ' href="https://t.me/sample/2?single">'
                '<video src="https://media.example.test/new.mp4?token=fresh"></video></a>'
            )
            page = _page_html([_message_block('2', fresh)])
            spider._fetch = lambda url: (200, url, page.encode('utf-8'))
            stale = {
                'id': 'v.token',
                'url': 'https://media.example.test/old.mp4?token=expired',
                'post_path': 'sample/2', 'media_index': 0, 'source_id': 'sample',
                'source_public_url': 'https://t.me/sample',
                'source_web_url': 'https://t.me/s/sample',
                'cached_at': time.time() - 3600,
            }
            spider._index_videos([stale])
            play = spider.playerContent('Telegram', mod._pack(stale), [])
            self.assertEqual('https://media.example.test/new.mp4?token=fresh', play.get('url'))
            with open(os.path.join(sandbox, 'index-v2.json'), encoding='utf-8') as fh:
                indexed = json.load(fh)['videos']['v.token']
            self.assertEqual('https://media.example.test/new.mp4?token=fresh', indexed['url'])


    def test_album_heavy_first_batch_tops_up_to_next_page(self):
        def album(post, count):
            players = ''.join(_player(post, direct=True) for _ in range(count))
            return (
                '<div class="tgme_widget_message_wrap js-widget_message_wrap" data-post="sample/%s">'
                '<div class="tgme_widget_message text_not_supported_wrap js-widget_message">'
                '<div class="tgme_widget_message_text">#sample 标题 %s</div>%s</div></div>'
            ) % (post, post, players)

        with load_tg('tg_channel_album_waterfall_test') as (spider, _):
            spider.init('')
            first_page = _page_html([
                album('4', 5), album('3', 5), album('2', 5), album('1', 3),
            ], '99')
            second_page = _page_html([_message_block('99', _player('99', direct=True))])
            pages = {
                'https://t.me/s/sample': first_page,
                'https://t.me/s/sample?before=99': second_page,
            }
            calls = []

            def fake_fetch(url):
                calls.append(url)
                return 200, url, pages[url].encode('utf-8')

            spider._fetch = fake_fetch
            result = spider.categoryContent('source:sample:all', 1, False, {})
            videos = [row for row in result['list'] if row.get('vod_tag') == 'video']
            self.assertEqual(19, len(videos), '4 个相册消息含 18 个视频时也应补读下一页')
            self.assertEqual(['https://t.me/s/sample', 'https://t.me/s/sample?before=99'], calls)
            self.assertEqual(1, result.get('pagecount'))

    def test_public_group_without_web_preview_reports_reason(self):
        with load_tg('tg_channel_group_no_preview_test') as (spider, _):
            spider.init('')
            page = (
                '<!doctype html><html><body><main>'
                '<div class="tgme_page_title">洋车</div>'
                '<div class="tgme_page_extra">1 member</div>'
                '<div class="tgme_page_action"></div></main></body></html>'
            )
            spider._fetch = lambda url: (200, url, page.encode('utf-8'))
            result = spider.categoryContent('source:sample:all', 1, False, {})
            text = '\n'.join((x.get('vod_content', '') + ' ' + x.get('vod_remarks', '')) for x in result['list'])
            self.assertIn('公开群组', text)
            self.assertIn('消息链接', text)

    def test_preview_restricted_channel_reports_reason(self):
        with load_tg('tg_channel_restricted_preview_test') as (spider, _):
            spider.init('')
            page = (
                '<!doctype html><html><body><main>'
                '<div class="tgme_page_title">受限频道</div>'
                '<div class="tgme_page_extra">51 868 subscribers</div>'
                '<div class="tgme_page_action"><a>Preview channel</a></div></main></body></html>'
            )
            spider._fetch = lambda url: (200, url, page.encode('utf-8'))
            result = spider.categoryContent('source:sample:all', 1, False, {})
            text = '\n'.join((x.get('vod_content', '') + ' ' + x.get('vod_remarks', '')) for x in result['list'])
            self.assertIn('没有开放网页预览', text)

    def test_public_group_single_post_uses_embed_fallback(self):
        with load_tg('tg_channel_group_embed_post_test') as (spider, _):
            spider.init('')
            join_page = (
                '<!doctype html><html><body><div class="tgme_page_extra">1 member</div></body></html>'
            )
            embed_page = (
                '<!doctype html><html><body>'
                '<div class="tgme_widget_message text_not_supported_wrap js-widget_message" data-post="sample/1">'
                '<div class="tgme_widget_message_text">#sample 标题 1</div>%s</div>'
                '</body></html>'
            ) % _player('1', direct=True)
            calls = []
            pages = {
                'https://t.me/s/sample/1': join_page,
                'https://t.me/sample/1?embed=1': embed_page,
            }

            def fake_fetch(url):
                calls.append(url)
                return 200, url, pages[url].encode('utf-8')

            spider._fetch = fake_fetch
            result = spider._browse_post('sample', '1')
            videos = [x for x in result['list'] if x.get('vod_tag') == 'video']
            self.assertTrue(any('标题 1' in x.get('vod_name', '') for x in videos), result['list'])
            self.assertEqual(['https://t.me/s/sample/1', 'https://t.me/sample/1?embed=1'], calls)


    def test_direct_mtproto_reads_account_channels_and_builds_stream_url(self):
        with load_tg('tg_mt_direct_test') as (spider, sandbox):
            data_dir = os.path.join(sandbox, 'tg-channel-data')
            os.makedirs(data_dir, exist_ok=True)
            with open(os.path.join(data_dir, 'tg-mtproto-config.json'), 'w', encoding='utf-8') as fh:
                json.dump({'api_id': 1, 'api_hash': 'a' * 32,
                           'session': os.path.join(data_dir, 'test.session'),
                           'proxy': '', 'port': 18795}, fh)
            spider.init('')
            self.assertTrue(spider.mt_direct)
            class_ids = [row.get('type_id') for row in spider.homeContent(False)['class']]
            self.assertIn('mtproto:channels', class_ids)

            spider._fetch = lambda url: (404, url, b'')
            mod = sys.modules[spider.__class__.__module__]
            # 账号频道分类只列用户自己添加的频道，第一张是添加入口。
            listing = spider.categoryContent('mtproto:channels', '1', False, {})
            self.assertIn('添加频道', listing['list'][0]['vod_name'])

            # 通过服务解析后加入账号列表。
            with mock.patch.object(mod, '_mt_http', return_value={
                    'ok': True, 'channel': {'peer': '-100123', 'title': '测试私密频道',
                                            'username': 'sample'}}):
                spider._mt_add_account('https://t.me/sample')
            listing = spider.categoryContent('mtproto:channels', '1', False, {})
            names = [row.get('vod_name') for row in listing['list']]
            self.assertIn('测试私密频道', names)
            added = [row for row in listing['list'] if row.get('vod_name') == '测试私密频道'][0]
            self.assertTrue(added['vod_id'].startswith('mtproto:'))
            self.assertIn('/chatpic', added['vod_pic'])
            self.assertIn('v=1', added['vod_pic'])

            with mock.patch.object(mod, '_mt_http', return_value={
                    'ok': True, 'videos': [
                        {'mt': True, 'peer': '-100123', 'msg': 42, 'title': '测试视频',
                         'overview': '合成描述', 'duration_seconds': 90}], 'has_more': True}):
                videos = spider.categoryContent('mtproto:-100123', '1', False, {})
            vid = videos['list'][0]['vod_id']
            self.assertEqual('测试视频', videos['list'][0]['vod_name'])
            self.assertIn('/thumb', videos['list'][0]['vod_pic'])
            self.assertIn('v=lg2', videos['list'][0]['vod_pic'])
            self.assertEqual(2, videos['pagecount'])
            mod = sys.modules[spider.__class__.__module__]
            with mock.patch.object(mod, '_mt_ensure_service', return_value=True):
                play = spider.playerContent('MTProto解析', vid, [])
            self.assertIn('peer=-100123&msg=42', play.get('url', ''))
            self.assertEqual(0, play.get('parse'))

    def test_account_channel_catvod_pages_forward_page_numbers_without_repeating_videos(self):
        with load_tg('tg_mt_account_pagination_test') as (spider, sandbox):
            data_dir = os.path.join(sandbox, 'tg-channel-data')
            os.makedirs(data_dir, exist_ok=True)
            with open(os.path.join(data_dir, 'tg-mtproto-config.json'), 'w', encoding='utf-8') as fh:
                json.dump({'api_id': 1, 'api_hash': 'a' * 32,
                           'session': os.path.join(data_dir, 'test.session'),
                           'proxy': '', 'port': 18795}, fh)
            spider.init('')
            mod = sys.modules[spider.__class__.__module__]
            calls = []

            def fake_http(path, params=None, timeout=30):
                calls.append((path, dict(params or {})))
                page = int(params['page'])
                return {'ok': True, 'videos': [
                    {'mt': True, 'peer': '-100123', 'msg': 300 - page,
                     'title': '账号视频 %d' % page, 'source_title': '测试频道'}
                ], 'has_more': page < 3}

            tid = 'mtproto:' + mod._pack({'peer': '-100123', 'title': '测试频道'})
            with mock.patch.object(mod, '_mt_http', side_effect=fake_http):
                pages = [spider.categoryContent(tid, str(page), False, {}) for page in (1, 2, 3)]

            self.assertEqual([1, 2, 3], [params['page'] for _, params in calls])
            self.assertEqual([2, 3, 3], [page['pagecount'] for page in pages])
            ids = [item['vod_id'] for page in pages for item in page['list']
                   if item.get('vod_tag') == 'video']
            self.assertEqual(3, len(ids))
            self.assertEqual(3, len(set(ids)), '跨页账号视频不得重复')
            self.assertEqual(['账号视频 1', '账号视频 2', '账号视频 3'], [
                item['vod_name'] for page in pages for item in page['list']
                if item.get('vod_tag') == 'video'])

    def test_account_channel_list_does_not_wait_for_remote_avatar_pages(self):
        with load_tg('tg_mt_avatar_nonblocking_test') as (spider, sandbox):
            with open(os.path.join(sandbox, 'tg-mtproto-config.json'), 'w', encoding='utf-8') as fh:
                json.dump({'api_id': 1, 'api_hash': 'a' * 32,
                           'session': os.path.join(sandbox, 'test.session'), 'port': 18795}, fh)
            with open(os.path.join(sandbox, 'account-channels.json'), 'w', encoding='utf-8') as fh:
                json.dump({'channels': [{'peer': '-100123', 'username': 'sample',
                                         'title': '测试账号频道'}]}, fh)
            mod = sys.modules[spider.__class__.__module__]
            requests = []
            spider._fetch = lambda url: (requests.append(url) or (404, url, b''))
            with mock.patch.object(mod, '_mt_http', return_value={'ok': True}):
                spider.init('')
                result = spider.categoryContent('mtproto:channels', '1', False, {})
            card = next(row for row in result['list'] if row.get('vod_name') == '测试账号频道')
            self.assertIn('/chatpic', card['vod_pic'])
            self.assertEqual([], requests,
                             'listing channels must not fetch each remote avatar synchronously')

    def test_opening_py_and_immediate_channel_click_start_only_one_service(self):
        with load_tg('tg_mt_startup_race_test') as (spider, sandbox):
            launched = threading.Event()
            launch_entered = threading.Event()
            foreground_probe = threading.Event()
            release_launch = threading.Event()
            responses = []
            errors = []

            class ServiceHandler(http.server.BaseHTTPRequestHandler):
                def log_message(self, *_args):
                    pass

                def do_GET(self):
                    if self.path == '/health':
                        if launch_entered.is_set() and not launched.is_set():
                            foreground_probe.set()
                        body = b'ok' if launched.is_set() else b'connecting'
                        self.send_response(200 if launched.is_set() else 503)
                    else:
                        body = json.dumps({'ok': True, 'videos': [], 'has_more': False}).encode()
                        self.send_response(200)
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

            server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), ServiceHandler)
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            with open(os.path.join(sandbox, 'tg-mtproto-config.json'), 'w', encoding='utf-8') as fh:
                json.dump({'api_id': 1, 'api_hash': 'a' * 32,
                           'session': os.path.join(sandbox, 'test.session'),
                           'port': server.server_port}, fh)
            with open(os.path.join(sandbox, 'account-channels.json'), 'w', encoding='utf-8') as fh:
                json.dump({'channels': [{'peer': '-100123', 'title': '合成频道'}]}, fh)
            # Only the existence check matters; no subprocess is actually run.
            with open(os.path.join(sandbox, 'tg-stream-server.py'), 'w', encoding='utf-8') as fh:
                fh.write('# synthetic inert service fixture\n')
            mod = sys.modules[spider.__class__.__module__]

            def launch(*_args, **_kwargs):
                launch_entered.set()
                release_launch.wait(3)
                launched.set()
                return mock.Mock()

            def open_channel():
                try:
                    responses.append(spider.categoryContent('mtproto:-100123', '1', False, {}))
                except Exception as exc:
                    errors.append(exc)

            click = threading.Thread(target=open_channel, daemon=True)
            try:
                with mock.patch.object(mod.subprocess, 'Popen', side_effect=launch) as spawn:
                    spider.init('')
                    self.assertTrue(launch_entered.wait(2), 'automatic warmup did not start service')
                    click.start()
                    self.assertTrue(foreground_probe.wait(2), 'foreground did not check connecting service')
                    release_launch.set()
                    click.join(timeout=4)
                    self.assertFalse(click.is_alive(), 'channel click did not recover after startup')
                    self.assertEqual([], errors)
                    self.assertEqual(1, len(responses))
                    self.assertEqual(1, spawn.call_count,
                                     'warmup and a foreground click must not launch competing session processes')
            finally:
                release_launch.set()
                if click.ident is not None:
                    click.join(timeout=4)
                server.shutdown()
                server.server_close()
                worker.join(timeout=2)

    def test_opening_current_py_starts_account_history_warmup_without_waiting(self):
        with load_tg('tg_mt_auto_warmup_test') as (spider, sandbox):
            data_dir = os.path.join(sandbox, 'tg-channel-data')
            os.makedirs(data_dir, exist_ok=True)
            with open(os.path.join(data_dir, 'tg-mtproto-config.json'), 'w', encoding='utf-8') as fh:
                json.dump({'api_id': 1, 'api_hash': 'a' * 32,
                           'session': os.path.join(data_dir, 'test.session'),
                           'proxy': '', 'port': 18795}, fh)
            with open(os.path.join(sandbox, 'account-channels.json'), 'w', encoding='utf-8') as fh:
                json.dump({'channels': [{'peer': '-100123', 'title': '已添加账号频道'}]}, fh)

            mod = sys.modules[spider.__class__.__module__]
            started = threading.Event()
            release = threading.Event()
            calls = []

            def slow_warmup_request(path, params=None, timeout=30):
                calls.append((path, params))
                started.set()
                release.wait(3)
                return {'ok': True}

            try:
                with mock.patch.object(mod, '_mt_http', side_effect=slow_warmup_request):
                    before = time.monotonic()
                    spider.init('')
                    spider.init('')
                    elapsed = time.monotonic() - before
                    self.assertLess(elapsed, 0.2, 'init must not wait for historical metadata warming')
                    self.assertTrue(started.wait(2), 'opening the PY should request warmup')
            finally:
                release.set()

            self.assertEqual('/warmup', calls[0][0])
            self.assertIsNone(calls[0][1])

    def test_account_channel_videos_are_indexed_for_recent_and_search(self):
        with load_tg('tg_mt_index_test') as (spider, sandbox):
            data_dir = os.path.join(sandbox, 'tg-channel-data')
            os.makedirs(data_dir, exist_ok=True)
            with open(os.path.join(data_dir, 'tg-mtproto-config.json'), 'w', encoding='utf-8') as fh:
                json.dump({'api_id': 1, 'api_hash': 'a' * 32,
                           'session': os.path.join(data_dir, 'test.session'),
                           'proxy': '', 'port': 18795}, fh)
            spider.init('')
            mod = sys.modules[spider.__class__.__module__]
            with mock.patch.object(mod, '_mt_http', return_value={
                    'ok': True, 'channel': {'peer': '-100123', 'title': '测试频道',
                                            'username': 'sample'}}):
                spider._mt_add_account('https://t.me/sample')
            with mock.patch.object(mod, '_mt_http', return_value={
                    'ok': True, 'videos': [
                        {'mt': True, 'peer': '-100123', 'msg': 42, 'title': '索引测试视频',
                         'overview': '可被搜索到', 'source_title': '测试频道'}], 'has_more': False}):
                spider.categoryContent('mtproto:-100123', '1', False, {})

            spider._refresh_sources()
            indexed = spider._indexed_videos()
            titles = [row.get('title') for row in indexed]
            self.assertIn('索引测试视频', titles)
            self.assertTrue(all(row.get('mt') for row in indexed if row.get('title') == '索引测试视频'))
            with mock.patch.object(mod, '_mt_http', return_value={
                    'ok': True, 'videos': [
                        {'mt': True, 'peer': '-100123', 'msg': 42, 'title': '索引测试视频',
                         'overview': '可被搜索到', 'source_title': '测试频道'}], 'has_more': False}):
                found = spider.searchContent('索引测试', False, '1')
            self.assertTrue(any('索引测试视频' in row.get('vod_name', '')
                                for row in found['list']), found['list'])
            with mock.patch.object(mod, '_mt_http', return_value={
                    'ok': True, 'videos': [
                        {'mt': True, 'peer': '-100123', 'msg': 42, 'title': '索引测试视频',
                         'overview': '可被搜索到', 'source_title': '测试频道'}], 'has_more': False}):
                recent = spider.categoryContent('all:videos', '1', False, {})
            self.assertTrue(any('索引测试视频' in row.get('vod_name', '')
                                for row in recent['list']), recent['list'])

    def test_account_channel_can_be_removed(self):
        with load_tg('tg_mt_remove_test') as (spider, sandbox):
            data_dir = os.path.join(sandbox, 'tg-channel-data')
            os.makedirs(data_dir, exist_ok=True)
            with open(os.path.join(data_dir, 'tg-mtproto-config.json'), 'w', encoding='utf-8') as fh:
                json.dump({'api_id': 1, 'api_hash': 'a' * 32,
                           'session': os.path.join(data_dir, 'test.session'),
                           'proxy': '', 'port': 18795}, fh)
            spider.init('')
            mod = sys.modules[spider.__class__.__module__]
            with mock.patch.object(mod, '_mt_http', return_value={
                    'ok': True, 'channel': {'peer': '-100123', 'title': '待移除频道',
                                            'username': 'sample'}}):
                spider._mt_add_account('https://t.me/sample')
            self.assertEqual(1, len(spider._read_account_state()))
            spider._mt_remove_account('-100123')
            self.assertEqual(0, len(spider._read_account_state()))

    def test_account_import_page_lists_dialogs_with_add_action(self):
        with load_tg('tg_mt_import_test') as (spider, sandbox):
            data_dir = os.path.join(sandbox, 'tg-channel-data')
            os.makedirs(data_dir, exist_ok=True)
            with open(os.path.join(data_dir, 'tg-mtproto-config.json'), 'w', encoding='utf-8') as fh:
                json.dump({'api_id': 1, 'api_hash': 'a' * 32,
                           'session': os.path.join(data_dir, 'test.session'),
                           'proxy': '', 'port': 18795}, fh)
            spider.init('')
            spider._fetch = lambda url: (404, url, b'')
            mod = sys.modules[spider.__class__.__module__]
            channels = [{'peer': '-100%03d' % index, 'title': '账号频道 %02d' % index}
                        for index in range(65)]
            with mock.patch.object(mod, '_mt_http', return_value={'ok': True, 'channels': channels}) as request:
                page = spider.categoryContent('mtproto.import', '1', False, {})
            self.assertEqual({'limit': 0}, request.call_args.args[1])
            self.assertEqual(65, len(page['list']))
            self.assertEqual(65, page['total'])
            self.assertEqual(1, page['pagecount'])
            self.assertEqual('账号频道 00', page['list'][0]['vod_name'])
            self.assertEqual('账号频道 64', page['list'][-1]['vod_name'])
            self.assertTrue(all(row['vod_id'].startswith('mtproto.add.') for row in page['list']))
            self.assertIn('/chatpic', page['list'][0]['vod_pic'])
            self.assertEqual([], spider._read_account_state(), '展示全部候选频道不能自动加入任一频道')
            selected = channels[7]
            with mock.patch.object(mod, '_mt_http', return_value={
                    'ok': True, 'channel': {'peer': selected['peer'], 'title': selected['title'],
                                            'username': 'selected_channel'}}), \
                    mock.patch.object(mod, '_mt_start_warmup') as warmup:
                spider.categoryContent('mtproto.add.' + selected['peer'], '1', False, {})
            warmup.assert_called_once_with(force=True)
            self.assertEqual([selected['peer']], [row['peer'] for row in spider._read_account_state()],
                             '点击一项只加入用户选择的频道')
            my_channels = spider.categoryContent('tg', '1', False, {})['list']
            picked = next(row for row in my_channels if row.get('vod_name') == selected['title'])
            self.assertTrue(picked['vod_id'].startswith('mtproto:'), picked)

    def test_my_channels_open_account_entries_and_deduplicate_public_username(self):
        with load_tg('tg_my_channels_unified_test') as (spider, sandbox):
            data_dir = os.path.join(sandbox, 'tg-channel-data')
            os.makedirs(data_dir, exist_ok=True)
            with open(os.path.join(data_dir, 'tg-mtproto-config.json'), 'w', encoding='utf-8') as fh:
                json.dump({'api_id': 1, 'api_hash': 'a' * 32,
                           'session': os.path.join(data_dir, 'test.session'),
                           'proxy': '', 'port': 18795}, fh)
            with open(os.path.join(sandbox, 'channels.json'), 'w', encoding='utf-8') as fh:
                json.dump({'channels': [
                    {'url': 'https://t.me/yangche_uu'},
                    {'url': 'https://t.me/fanchameiti'},
                    {'url': 'https://t.me/public_only'},
                ], 'proxy': ''}, fh)
            with open(os.path.join(sandbox, 'account-channels.json'), 'w', encoding='utf-8') as fh:
                json.dump({'channels': [
                    {'peer': '-100yangche', 'username': 'yangche_uu', 'title': '账号频道杨车'},
                    {'peer': '-100fan', 'username': 'fanchameiti', 'title': '账号频道反差'},
                    {'peer': '-100private', 'username': '', 'title': '账号私有频道'},
                ]}, fh)
            spider.init('')
            listing = spider.categoryContent('tg', '1', False, {})
            rows = listing['list']
            names = [row.get('vod_name') for row in rows]
            ids = [row.get('vod_id') for row in rows]
            self.assertIn('账号频道杨车', names)
            self.assertIn('账号频道反差', names)
            self.assertIn('账号私有频道', names)
            self.assertIn('@public_only', names)
            self.assertNotIn('@yangche_uu', names)
            self.assertNotIn('@fanchameiti', names)
            self.assertEqual(1, sum(row.get('vod_name') == '账号频道杨车' for row in rows),
                             '同一 username 在公开状态和账号状态中只能展示一次')
            self.assertEqual(1, sum(row.get('vod_name') == '账号频道反差' for row in rows),
                             '两个状态的同一 username 不能重复展示')
            account_card = next(row for row in rows if row.get('vod_name') == '账号频道杨车')
            public_card = next(row for row in rows if row.get('vod_name') == '@public_only')
            self.assertTrue(account_card['vod_id'].startswith('mtproto:'))
            self.assertEqual('source:public_only:all', public_card['vod_id'])
            self.assertNotIn('source:mt:', account_card['vod_id'])

            mod = sys.modules[spider.__class__.__module__]
            calls = []
            with mock.patch.object(mod, '_mt_http', return_value={
                    'ok': True, 'videos': [], 'has_more': False}) as request:
                opened = spider.categoryContent(account_card['vod_id'], '1', False, {})
            calls.append(request.call_args.args[0])
            self.assertEqual(['/channel'], calls)
            self.assertEqual('-100yangche', request.call_args.args[1]['peer'])
            self.assertEqual(1, request.call_args.args[1]['page'])
            self.assertTrue(opened['list'])

    def test_my_channels_management_removes_account_entry_with_peer_route(self):
        with load_tg('tg_my_channels_manage_unified_test') as (spider, sandbox):
            data_dir = os.path.join(sandbox, 'tg-channel-data')
            os.makedirs(data_dir, exist_ok=True)
            with open(os.path.join(data_dir, 'tg-mtproto-config.json'), 'w', encoding='utf-8') as fh:
                json.dump({'api_id': 1, 'api_hash': 'a' * 32,
                           'session': os.path.join(data_dir, 'test.session'),
                           'proxy': '', 'port': 18795}, fh)
            with open(os.path.join(sandbox, 'channels.json'), 'w', encoding='utf-8') as fh:
                json.dump({'channels': [
                    {'url': 'https://t.me/sample'},
                    {'url': 'https://t.me/delete_me'},
                ], 'proxy': ''}, fh)
            with open(os.path.join(sandbox, 'account-channels.json'), 'w', encoding='utf-8') as fh:
                json.dump({'channels': [
                    {'peer': '-100delete', 'username': 'delete_me', 'title': '待删除账号频道'},
                ]}, fh)
            spider.init('')
            manage = spider.categoryContent('tg.manage', '1', False, {})
            ids = [row.get('vod_id') for row in manage['list']]
            self.assertIn('mtproto.remove.-100delete', ids)
            self.assertNotIn('tg.remove.mt', ' '.join(ids))

            result = spider.categoryContent('mtproto.remove.-100delete', '1', False, {})
            self.assertEqual([], spider._read_account_state())
            result_names = [row.get('vod_name') for row in result['list']]
            self.assertNotIn('待删除账号频道', result_names)
            self.assertIn('@delete_me', result_names, '移除账号条目不应删除公开频道记录')
            with open(os.path.join(sandbox, 'channels.json'), encoding='utf-8') as fh:
                public_state = json.load(fh)
            self.assertEqual(2, len(public_state['channels']))

    def test_account_picker_error_returns_first_page_without_name_error(self):
        with load_tg('tg_mt_import_error_page_test') as (spider, sandbox):
            data_dir = os.path.join(sandbox, 'tg-channel-data')
            os.makedirs(data_dir, exist_ok=True)
            with open(os.path.join(data_dir, 'tg-mtproto-config.json'), 'w', encoding='utf-8') as fh:
                json.dump({'api_id': 1, 'api_hash': 'a' * 32,
                           'session': os.path.join(data_dir, 'test.session'),
                           'proxy': '', 'port': 18795}, fh)
            spider.init('')
            mod = sys.modules[spider.__class__.__module__]
            with mock.patch.object(mod, '_mt_http', side_effect=RuntimeError('service unavailable')):
                page = spider.categoryContent('mtproto.import', '1', False, {})
            self.assertEqual(1, page['page'])
            self.assertEqual(1, page['pagecount'])
            self.assertIn('账号频道读取失败', page['list'][0]['vod_name'])

    def test_resolver_rest_endpoints_split_list_and_resolve(self):
        with load_tg('tg_channel_resolver_rest_test') as (spider, _):
            spider.init(json.dumps({
                'mtproto_resolver_url': 'http://127.0.0.1:8787/api/mtproto',
                'mtproto_resolver_listing': False,
            }))
            self.assertEqual(
                ('http://127.0.0.1:8787/api/mtproto/list',
                 'http://127.0.0.1:8787/api/mtproto/resolve'),
                spider._resolver_endpoints())
            calls = []

            def fake_post(url, payload):
                calls.append((url, payload))
                if url.endswith('/api/mtproto/list'):
                    return {'ok': True, 'title': '反差媒体库', 'videos': [{
                        'postPath': 'sample/8142', 'messageId': '8142', 'mediaIndex': 7,
                        'title': '反差媒体库 #8142 · 8', 'text': '#sample', 'url': '',
                        'poster': '', 'durationSeconds': 16,
                    }]}
                return {'ok': True, 'url': 'http://127.0.0.1:8787/api/stream?channel=sample&msg=8142',
                        'container': 'mp4', 'headers': {}}

            spider._post_json = fake_post
            source = {'id': 'sample', 'username': 'sample', 'title': '反差媒体库', 'custom_title': True,
                      'public_url': 'https://t.me/sample', 'web_url': 'https://t.me/s/sample'}
            rows = spider._load_via_resolver(source)
            self.assertEqual(1, len(rows))
            self.assertEqual('sample/8142', rows[0]['post_path'])
            self.assertEqual('http://127.0.0.1:8787/api/mtproto/list', calls[0][0])
            self.assertEqual('反差媒体库', calls[0][1].get('sourceTitle'))

            video = dict(rows[0], source_public_url='https://t.me/sample', link='https://t.me/sample/8142')
            mod = sys.modules[spider.__class__.__module__]
            payload = mod._pack(video)
            play = spider.playerContent('MTProto解析', 'v.' + payload, [])
            self.assertEqual('http://127.0.0.1:8787/api/stream?channel=sample&msg=8142', play.get('url'))
            self.assertEqual('http://127.0.0.1:8787/api/mtproto/resolve', calls[-1][0])
            self.assertEqual('8142', calls[-1][1].get('messageId'))
            self.assertEqual('反差媒体库', calls[-1][1].get('sourceTitle'))

            detail = spider.detailContent(['v.' + payload])['list'][0]
            self.assertEqual('MTProto解析', detail.get('vod_play_from'))
            self.assertIn('已配置 MTProto 解析网关', detail.get('vod_content', ''))

    def test_legacy_resolver_single_endpoint_keeps_action_protocol(self):
        with load_tg('tg_channel_resolver_legacy_test') as (spider, _):
            spider.init(json.dumps({'mtproto_resolver_url': 'http://resolver.example.test/mtproto'}))
            self.assertEqual(('http://resolver.example.test/mtproto', 'http://resolver.example.test/mtproto'),
                             spider._resolver_endpoints())
            calls = []
            spider._post_json = lambda url, payload: (calls.append((url, payload)) or
                                                       {'ok': True, 'url': 'http://media.example.test/v.mp4'})
            video = {'post_path': 'sample/8142', 'source_id': 'sample', 'message_id': '8142',
                     'media_index': 7, 'source_title': '反差媒体库'}
            mod = sys.modules[spider.__class__.__module__]
            play = spider.playerContent('MTProto解析', 'v.' + mod._pack(video), [])
            self.assertEqual('http://media.example.test/v.mp4', play.get('url'))
            self.assertEqual('http://resolver.example.test/mtproto', calls[-1][0])


class MTProtoHttpTests(unittest.TestCase):
    class _Response(object):
        def __init__(self, data):
            self._data = data

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return self._data

    @staticmethod
    def _http_error(body):
        return urllib.error.HTTPError(
            'http://127.0.0.1:8795/channel', 502, 'Bad Gateway', {},
            io.BytesIO(body.encode('utf-8')))

    def test_mt_http_surfaces_server_error_body(self):
        with load_tg('tg_mt_http_error_test') as (spider, _):
            spider.init('')
            mod = sys.modules[spider.__class__.__module__]
            opener = mock.Mock()
            opener.open.side_effect = self._http_error('channel failed: ValueError: boom')
            with mock.patch.object(mod, '_mt_ensure_service', return_value=True), \
                    mock.patch.object(mod.urllib.request, 'build_opener', return_value=opener):
                with self.assertRaises(RuntimeError) as raised:
                    mod._mt_http('/channel', {'peer': '-100123'})
            self.assertIn('channel failed: ValueError: boom', str(raised.exception))

    def test_mt_http_does_not_repeat_a_channel_deadline_failure(self):
        with load_tg('tg_mt_http_deadline_test') as (spider, _):
            spider.init('')
            mod = sys.modules[spider.__class__.__module__]
            opener = mock.Mock()
            opener.open.side_effect = urllib.error.HTTPError(
                'http://127.0.0.1:18795/channel', 504, 'Gateway Timeout', {},
                io.BytesIO(b'channel timed out; retry after metadata warmup'))
            with mock.patch.object(mod, '_mt_ensure_service', return_value=True), \
                    mock.patch.object(mod.urllib.request, 'build_opener', return_value=opener):
                with self.assertRaises(RuntimeError):
                    mod._mt_http('/channel', {'peer': '-100123'})
            self.assertEqual(1, opener.open.call_count,
                             'do not immediately repeat work that already exhausted its deadline')

    def test_mt_http_retries_once_on_bad_gateway(self):
        with load_tg('tg_mt_http_retry_test') as (spider, _):
            spider.init('')
            mod = sys.modules[spider.__class__.__module__]
            opener = mock.Mock()
            opener.open.side_effect = [
                self._http_error('channel failed: ValueError: transient'),
                self._Response(b'{"ok": true, "videos": []}'),
            ]
            with mock.patch.object(mod, '_mt_ensure_service', return_value=True), \
                    mock.patch.object(mod.urllib.request, 'build_opener', return_value=opener), \
                    mock.patch.object(mod.time, 'sleep', return_value=None):
                value = mod._mt_http('/channel', {'peer': '-100123'})
            self.assertEqual({'ok': True, 'videos': []}, value)
            self.assertEqual(2, opener.open.call_count)
    def test_mtproto_category_unpacks_peer_payload(self):
        with load_tg('tg_mt_peer_payload_test') as (spider, sandbox):
            data_dir = os.path.join(sandbox, 'tg-channel-data')
            os.makedirs(data_dir, exist_ok=True)
            with open(os.path.join(data_dir, 'tg-mtproto-config.json'), 'w', encoding='utf-8') as fh:
                json.dump({'api_id': 1, 'api_hash': 'a' * 32,
                           'session': os.path.join(data_dir, 'test.session'),
                           'proxy': '', 'port': 18795}, fh)
            spider.init('')
            self.assertTrue(spider.mt_direct)
            mod = sys.modules[spider.__class__.__module__]
            captured = {}

            def fake_http(path, params=None, timeout=30):
                captured['path'] = path
                captured['params'] = params
                return {'ok': True, 'videos': [
                    {'mt': True, 'peer': '-100123', 'msg': 42, 'title': '测试视频'}]}

            with mock.patch.object(mod, '_mt_http', side_effect=fake_http):
                tid = 'mtproto:' + mod._pack({'peer': '-100123', 'title': '测试私密频道'})
                videos = spider.categoryContent(tid, '1', False, {})
            self.assertEqual('/channel', captured['path'])
            self.assertEqual('-100123', captured['params']['peer'])
            self.assertEqual('测试视频', videos['list'][0]['vod_name'])

    def test_mtproto_category_accepts_plain_numeric_peer(self):
        with load_tg('tg_mt_plain_peer_test') as (spider, sandbox):
            data_dir = os.path.join(sandbox, 'tg-channel-data')
            os.makedirs(data_dir, exist_ok=True)
            with open(os.path.join(data_dir, 'tg-mtproto-config.json'), 'w', encoding='utf-8') as fh:
                json.dump({'api_id': 1, 'api_hash': 'a' * 32,
                           'session': os.path.join(data_dir, 'test.session'),
                           'proxy': '', 'port': 18795}, fh)
            spider.init('')
            mod = sys.modules[spider.__class__.__module__]
            captured = {}

            def fake_http(path, params=None, timeout=30):
                captured['params'] = params
                return {'ok': True, 'videos': []}

            with mock.patch.object(mod, '_mt_http', side_effect=fake_http):
                spider.categoryContent('mtproto:-100123', '1', False, {})
            self.assertEqual('-100123', captured['params']['peer'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
