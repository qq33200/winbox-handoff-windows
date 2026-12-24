#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# 本文件只提供通用技术实现：造铲子，不评判用它挖什么。
# 不因名称、标题、描述等文字信息判定内容或用途；用途与判断权归使用者。

"""磁力源 PikPak 内容索引只读快览回归；全部使用合成夹具，不联网、不读真实配置。"""
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import magnet


class FakeResponse:
    def __init__(self, payload):
        self._raw = json.dumps(payload).encode('utf-8')

    def read(self, _size=None):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class FakeOpener:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    def open(self, req, timeout=None):
        self.calls.append((req.full_url, req.get_method(), req.data))
        return FakeResponse(self.replies.pop(0))


class PikPakIndexTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='magnet-index-test-')
        self.old_env = dict(os.environ)
        for key in ('HOME', 'USERPROFILE', 'PIKPAK_HOME', 'TEMP', 'TMP'):
            os.environ[key] = self.tmp.name

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.old_env)
        self.tmp.cleanup()

    def test_resolve_flattens_nested_index_without_writing_drive(self):
        gcid = 'ab' * 20
        index = {'list': {'resources': [{
            'name': 'Sample', 'is_dir': True,
            'dir': {'resources': [
                {'name': '01.mp4', 'file_size': '12345', 'meta': {'hash': gcid, 'mime_type': 'video/mp4'}},
                {'name': 'Part', 'is_dir': True, 'dir': {'resources': [
                    {'name': '02.mkv', 'file_size': '67890', 'meta': {'hash': 'cd' * 20}},
                ]}},
            ]},
        }], 'next_page_token': ''}}
        opener = FakeOpener([{'captcha_token': 'synthetic'}, index])
        got = magnet._pikpak_index_resolve('magnet:?xt=urn:btih:' + 'A' * 40,
                                           'Bearer synthetic', '', opener=opener)
        self.assertEqual(got['name'], 'Sample')
        self.assertFalse(got['truncated'])
        self.assertEqual([x['path'] for x in got['files']], ['01.mp4', 'Part/02.mkv'])
        self.assertEqual(got['files'][0]['size'], '12345')
        self.assertEqual(got['files'][0]['gcid'], gcid.upper())
        self.assertTrue(all('/drive/v1/files' not in url for url, _m, _b in opener.calls))
        self.assertTrue(any('resource/list' in url for url, _m, _b in opener.calls))

    def test_resolve_miss_returns_none(self):
        miss = {'list': {'resources': [{'name': 'placeholder', 'file_size': '0',
                                        'meta': {'hash': ''}}]}}
        opener = FakeOpener([{'captcha_token': 'synthetic'}, miss])
        got = magnet._pikpak_index_resolve('magnet:?xt=urn:btih:' + 'A' * 40,
                                           'synthetic', '', opener=opener)
        self.assertIsNone(got)

    def test_host_detail_appends_index_without_changing_playback(self):
        spider = magnet.Spider()
        spider.init({'pikpak_token': 'Bearer synthetic'})
        magnet_uri = 'magnet:?xt=urn:btih:' + 'A' * 40
        hit = {'name': 'Sample', 'truncated': False,
               'files': [{'path': '01.mp4', 'name': '01.mp4', 'size': '12345', 'gcid': 'ab' * 20}]}
        with mock.patch.object(magnet, '_app_capabilities', return_value={'version': 1, 'exactFile': True}), \
                mock.patch.object(magnet, '_app_resolve', return_value={'ready': False, 'status': 'pending'}), \
                mock.patch.object(magnet, '_pikpak_index_resolve', return_value=hit):
            row = spider._host_detail('m.' + magnet._b64e(magnet_uri), magnet_uri)['list'][0]
        self.assertIn('PikPak 内容索引快览', row['vod_content'])
        self.assertIn('不占用网盘空间', row['vod_content'])
        self.assertIn('01.mp4', row['vod_content'])
        self.assertEqual(row['vod_play_url'], '')

    def test_index_can_be_disabled(self):
        spider = magnet.Spider()
        spider.init({'pikpak_token': 'Bearer synthetic', 'pikpak_index': '0'})
        with mock.patch.object(magnet, '_pikpak_index_resolve',
                               side_effect=AssertionError('should not query index')):
            self.assertEqual(spider._pikpak_index_note('magnet:?xt=urn:btih:' + 'A' * 40), '')


if __name__ == '__main__':
    unittest.main()
