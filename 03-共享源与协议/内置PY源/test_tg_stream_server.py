# 本文件只提供通用技术实现：造铲子，不评判用它挖什么。
# 不因名称、标题、描述等文字信息判定内容或用途；用途与判断权归使用者。
"""随包 MTProto 流服务回归：连接就绪门闩与账号列表实体缓存。"""
import asyncio
import contextlib
import importlib.util
import http.client
import socket
import struct
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.error
import urllib.request
from unittest import mock

SRC_SERVER = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'tg-stream-server.py')


def patterned_bytes(size):
    return bytes((index * 17) % 251 for index in range(size))


def wait_until(predicate, message, timeout=2):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        threading.Event().wait(0.01)
    raise AssertionError(message)


class FakeDialog(object):
    def __init__(self, peer, title):
        self.id = int(peer)
        self.name = title
        self.is_channel = True
        self.is_group = False
        self.entity = types.SimpleNamespace(id=self.id, title=title,
                                            photo=types.SimpleNamespace(photo='photo-ref'))


class FakeMessage(object):
    def __init__(self, index, video=True):
        self.id = index
        self.text = '视频 %d' % index
        self.video = (types.SimpleNamespace(mime_type='video/mp4', name='v%d.mp4' % index,
                                            duration=10, size=8 * 1024 * 1024)
                      if video else None)
        self.document = None


class TelegramDownloadFake(object):
    """Model public iter_download, including unaligned seeks and wire limits.

    Default getFile requests require 4 KiB alignment, a 512 KiB cap, and a
    limit dividing 1 MiB. Telethon handles arbitrary public iterator offsets
    through its generic path; they are not raw getFile wire offsets.
    """
    def __init__(self, source, memoryviews=False, fault=None, before_read=None):
        self.source = source
        self.memoryviews = memoryviews
        self.fault = fault
        self.before_read = before_read
        self.calls = []
        self.streams = []
        self.wire_reads = []

    def __call__(self, media, **kwargs):
        request = kwargs['request_size']
        if (request < 4096 or request > 512 * 1024 or
                request % 4096 or (1024 * 1024) % request):
            raise ValueError('invalid Telegram request limit: %r' % request)
        if kwargs.get('file_size') != len(self.source):
            raise AssertionError('iterator must receive the actual media size')
        self.calls.append(kwargs)
        owner = self

        class Stream(object):
            def __init__(self):
                self.offset = kwargs['offset']
                self.closed = False
                self.exhausted = False

            def __aiter__(self):
                return self

            async def __anext__(self):
                if self.closed or self.exhausted or self.offset >= len(owner.source):
                    raise StopAsyncIteration
                if owner.before_read:
                    await owner.before_read(self.offset)
                # Record the aligned wire envelope for the generic iterator.
                wire_offset = self.offset - self.offset % 4096
                owner.wire_reads.append((wire_offset, request))
                end = min(len(owner.source), self.offset + kwargs['chunk_size'])
                data = owner.source[self.offset:end]
                if owner.fault is not None:
                    data = owner.fault(self.offset, data)
                    self.exhausted = True
                self.offset = end
                return memoryview(data) if owner.memoryviews else data

            async def close(self):
                self.closed = True

        stream = Stream()
        self.streams.append(stream)
        return stream


class FakeTelegramClient(object):
    def __init__(self, session, api_id, api_hash, proxy=None):
        self.session = session
        self.dialogs = [FakeDialog('-100123', '测试频道')]
        self.fail_get_entity = False
        self.entity_calls = 0
        self.messages = [FakeMessage(index) for index in range(1000, 0, -1)]
        self.message_calls = []
        self.call_budget = None
        self.older_history = threading.Event()
        self.release_history = threading.Event()
        self.hold_older_history = False
        self.download_calls = 0
        self.media_info_calls = 0

    async def connect(self):
        return True

    async def disconnect(self):
        return True

    async def iter_dialogs(self, limit=None):
        for row in self.dialogs[:limit or len(self.dialogs)]:
            yield row

    async def get_entity(self, target):
        self.entity_calls += 1
        if self.fail_get_entity:
            raise ValueError('entity lookup failed')
        for row in self.dialogs:
            if str(row.id) == str(target):
                return row.entity
        raise ValueError('entity not found')

    async def get_messages(self, ent, limit=None, ids=None, offset_id=0, filter=None):
        self.message_calls.append((str(ent.id), offset_id, filter))
        if self.call_budget is not None and len(self.message_calls) > self.call_budget:
            raise TimeoutError('synthetic history scan exceeded request budget')
        if offset_id and self.hold_older_history:
            self.older_history.set()
            await asyncio.to_thread(self.release_history.wait, 5)
        rows = self.messages
        if ids is not None:
            self.media_info_calls += 1
            return [row for row in rows if row.id in ids]
        if filter is not None:
            rows = [row for row in rows if row.video is not None]
        if offset_id:
            rows = [row for row in rows if row.id < offset_id]
        return rows[:limit] if limit else rows[:48]

    async def download_media(self, media, file=None, thumb=None, progress_callback=None):
        self.download_calls += 1
        data = b'\xff\xd8\xff\xe0fake-jpeg'
        if hasattr(file, 'write'):
            file.write(data)
            return None
        return data


@contextlib.contextmanager
def load_server(name='tg_stream_server_test'):
    with tempfile.TemporaryDirectory(prefix='tg-stream-test-') as sandbox:
        copied = os.path.join(sandbox, 'tg-stream-server.py')
        shutil.copyfile(SRC_SERVER, copied)
        data = os.path.join(sandbox, 'tg-channel-data')
        os.makedirs(data, exist_ok=True)
        with open(os.path.join(data, 'tg-mtproto-config.json'), 'w', encoding='utf-8') as fh:
            json.dump({'api_id': 1, 'api_hash': 'a' * 32,
                       'session': os.path.join(data, 'test.session'), 'port': 8795}, fh)
        fake = types.ModuleType('telethon')
        fake.TelegramClient = FakeTelegramClient
        fake_tl = types.ModuleType('telethon.tl')
        fake_tl.functions = types.SimpleNamespace(channels=types.SimpleNamespace(
            GetFullChannelRequest=lambda channel: None))
        fake_tl.types = types.SimpleNamespace(
            PhotoStrippedSize=type('PhotoStrippedSize', (object,), {}),
            PhotoSizeEmpty=type('PhotoSizeEmpty', (object,), {}),
            InputMessagesFilterVideo=type('InputMessagesFilterVideo', (object,), {}))
        spec = importlib.util.spec_from_file_location(name, copied)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        with mock.patch.dict(sys.modules, {'telethon': fake, 'telethon.tl': fake_tl}):
            try:
                spec.loader.exec_module(mod)
                yield mod
            finally:
                sys.modules.pop(name, None)
                if not mod.loop.is_running() and not mod.loop.is_closed():
                    mod.loop.close()


@contextlib.contextmanager
def serve(mod):
    """Exercise the real HTTP handler and coroutine loop, never the installed service."""
    mod.ready.set()
    worker = threading.Thread(target=mod.loop.run_forever, daemon=True)
    worker.start()
    server = mod.ThreadingHTTPServer(('127.0.0.1', 0), mod.Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield 'http://127.0.0.1:%d' % server.server_port
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        async def cancel_pending():
            pending = [task for task in asyncio.all_tasks() if task is not asyncio.current_task()]
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        asyncio.run_coroutine_threadsafe(cancel_pending(), mod.loop).result(timeout=3)
        mod.loop.call_soon_threadsafe(mod.loop.stop)
        worker.join(timeout=2)
        if not mod.loop.is_running() and not mod.loop.is_closed():
            mod.loop.close()


def get_json(base, path, timeout=5):
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(base + path, timeout=timeout) as response:
        return json.loads(response.read().decode('utf-8'))


def wait_warmup_state(base, expected):
    deadline = time.monotonic() + 3
    jobs = []
    while time.monotonic() < deadline:
        jobs = get_json(base, '/warmup?status=1')['jobs']
        if jobs and all(job['state'] == expected for job in jobs):
            return jobs
        threading.Event().wait(0.01)
    raise AssertionError('warmup did not reach %s: %r' % (expected, jobs))


class StreamServerTests(unittest.TestCase):
    def test_interrupted_incremental_warmup_resumes_without_losing_new_videos(self):
        with load_server('tg_stream_incremental_resume_test') as mod:
            state_path = os.path.join(mod.DATA, 'account-channels.json')
            with open(state_path, 'w', encoding='utf-8') as fh:
                json.dump({'channels': [{'peer': '-100123'}]}, fh)
            mod.client.messages = [FakeMessage(index) for index in range(1000, 875, -1)]
            with serve(mod) as base:
                get_json(base, '/warmup')
                wait_warmup_state(base, 'complete')
                mod.client.messages = [FakeMessage(index) for index in range(1300, 1000, -1)] + mod.client.messages
                original = mod.client.get_messages
                fail_once = [True]

                async def interrupted(ent, **kwargs):
                    if kwargs.get('offset_id') == 1201 and fail_once[0]:
                        fail_once[0] = False
                        raise TimeoutError('synthetic interrupted incremental scan')
                    return await original(ent, **kwargs)

                mod.client.get_messages = interrupted
                get_json(base, '/warmup')
                wait_warmup_state(base, 'failed')
                # Reload the service module while preserving only its sandbox
                # metadata. No in-memory task or checkpoint survives this restart.
            spec = importlib.util.spec_from_file_location('tg_stream_restarted_test', mod.__file__)
            restarted = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(restarted)
            restarted.client.messages = mod.client.messages
            with serve(restarted) as base:
                get_json(base, '/warmup')
                jobs = wait_warmup_state(base, 'complete')
                self.assertEqual(425, jobs[0]['videos'], 'resume must not skip the gap between new and old videos')
                page = get_json(base, '/channel?peer=-100123&page=2&size=200')
                self.assertEqual(200, len(page['videos']))
                self.assertEqual(1100, page['videos'][0]['msg'])
                self.assertEqual(901, page['videos'][-1]['msg'])

    def test_first_history_scan_resumes_after_service_restart(self):
        with load_server('tg_stream_initial_resume_test') as mod:
            with open(os.path.join(mod.DATA, 'account-channels.json'), 'w', encoding='utf-8') as fh:
                json.dump({'channels': [{'peer': '-100123'}]}, fh)
            mod.client.messages = [FakeMessage(index) for index in range(1000, 875, -1)]
            mod.client.hold_older_history = True
            try:
                with serve(mod) as base:
                    get_json(base, '/warmup')
                    self.assertTrue(mod.client.older_history.wait(2))
            finally:
                mod.client.release_history.set()
            spec = importlib.util.spec_from_file_location('tg_stream_initial_restarted_test', mod.__file__)
            restarted = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(restarted)
            restarted.client.messages = mod.client.messages
            with serve(restarted) as base:
                get_json(base, '/warmup')
                self.assertEqual(125, wait_warmup_state(base, 'complete')[0]['videos'])
                self.assertEqual(901, restarted.client.message_calls[0][1],
                                 'restart should resume the persisted older cursor, not rescan from zero')
                last = get_json(base, '/channel?peer=-100123&page=3&size=48')
                self.assertEqual(29, len(last['videos']))
                self.assertEqual(876, last['videos'][-1]['msg'])
                self.assertFalse(last['has_more'])

    def test_channel_http_skips_twenty_thousand_text_posts_with_video_filter(self):
        with load_server('tg_stream_text_history_test') as mod:
            mod.client.messages = [FakeMessage(index, video=False) for index in range(30000, 10000, -1)] + [
                FakeMessage(9000), FakeMessage(7000), FakeMessage(2000)]
            mod.client.call_budget = 3
            with serve(mod) as base:
                try:
                    data = get_json(base, '/channel?peer=-100123&page=1&size=2')
                except urllib.error.HTTPError as exc:
                    self.fail('sparse video channel must stay usable: ' + exc.read().decode('utf-8'))
            self.assertEqual([9000, 7000], [row['msg'] for row in data['videos']])
            self.assertTrue(data['has_more'])
            self.assertLessEqual(len(mod.client.message_calls), 3)
            self.assertTrue(all(isinstance(filter_obj, mod.types.InputMessagesFilterVideo)
                                for _, _, filter_obj in mod.client.message_calls))

    def test_background_cache_flush_does_not_block_foreground_channel(self):
        with load_server('tg_stream_slow_disk_test') as mod:
            mod.client.dialogs.append(FakeDialog('-100456', '前台频道'))
            with open(os.path.join(mod.DATA, 'account-channels.json'), 'w', encoding='utf-8') as fh:
                json.dump({'channels': [{'peer': '-100123'}]}, fh)
            flush_started = threading.Event()
            release_flush = threading.Event()
            original_fsync = mod.os.fsync
            original_messages = mod.client.get_messages

            def slow_fsync(fd):
                flush_started.set()
                if not release_flush.wait(3):
                    raise TimeoutError('synthetic disk flush was not released')
                return original_fsync(fd)

            async def messages_after_http_reply(ent, **kwargs):
                # Let the warmup acknowledgement return before the disk stalls.
                await asyncio.sleep(0.02)
                return await original_messages(ent, **kwargs)

            mod.client.get_messages = messages_after_http_reply
            with serve(mod) as base, mock.patch.object(mod.os, 'fsync', side_effect=slow_fsync), \
                    mock.patch.object(mod, '_CHANNEL_REQUEST_TIMEOUT', 0.4):
                try:
                    get_json(base, '/warmup')
                    self.assertTrue(flush_started.wait(2), 'metadata checkpoint was not written')
                    try:
                        page = get_json(base, '/channel?peer=-100456&page=1&size=2', timeout=1)
                    except (urllib.error.URLError, TimeoutError) as exc:
                        if isinstance(exc, urllib.error.HTTPError):
                            exc.close()
                        self.fail('background metadata disk I/O blocked the foreground: %s' % exc)
                    self.assertEqual([1000, 999], [row['msg'] for row in page['videos']])
                finally:
                    release_flush.set()
                wait_warmup_state(base, 'complete')

    def test_warmup_caches_all_added_channel_metadata_and_yields_to_foreground(self):
        with load_server('tg_stream_warmup_test') as mod:
            mod.client.dialogs = [
                FakeDialog('-100123', '已添加频道'),
                FakeDialog('-100456', '未添加候选频道'),
            ]
            mod.client.messages = [FakeMessage(index) for index in range(1000, 875, -1)]
            state_path = os.path.join(mod.DATA, 'account-channels.json')
            with open(state_path, 'w', encoding='utf-8') as fh:
                json.dump({'channels': [{'peer': '-100123', 'title': '已添加频道'}]}, fh)

            mod.client.hold_older_history = True
            with serve(mod) as base:
                started = get_json(base, '/warmup')
                self.assertEqual(['-100123'], started['scheduled'])
                try:
                    self.assertTrue(mod.client.older_history.wait(3), 'background warmup did not continue history')
                    # An older background request is deliberately blocked. The
                    # foreground must return now, not wait for its release.
                    calls_before_foreground = len(mod.client.message_calls)
                    foreground = get_json(base, '/channel?peer=-100123&page=1&size=2')
                    self.assertEqual([1000, 999], [row['msg'] for row in foreground['videos']])
                    self.assertEqual(calls_before_foreground, len(mod.client.message_calls),
                                     'already warmed pages must use the partial metadata cache')
                finally:
                    mod.client.release_history.set()

                deadline = time.monotonic() + 3
                status = {'jobs': []}
                while time.monotonic() < deadline:
                    status = get_json(base, '/warmup?status=1')
                    if any(job['peer'] == '-100123' and job['state'] == 'complete'
                           for job in status['jobs']):
                        break
                    threading.Event().wait(0.01)
                self.assertEqual([('-100123', 'complete')],
                                 [(job['peer'], job['state']) for job in status['jobs']])

                calls_before_cache_hit = len(mod.client.message_calls)
                cached = get_json(base, '/channel?peer=-100123&page=2&size=48')
                self.assertEqual(48, len(cached['videos']))
                self.assertEqual(calls_before_cache_hit, len(mod.client.message_calls),
                                 'completed metadata cache must serve channel pages without Telegram calls')
                self.assertEqual(0, mod.client.download_calls, 'metadata warmup must not download video or thumbnails')
                offsets = [offset for peer, offset, _ in mod.client.message_calls if peer == '-100123']
                self.assertEqual([0, 901, 876], offsets,
                                 'foreground cached reads must not duplicate background scanning')

                mod.client.messages.insert(0, FakeMessage(1200))
                refreshed = get_json(base, '/warmup')
                self.assertEqual(['-100123'], refreshed['scheduled'],
                                 'a later PY open must check for newly posted videos')
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline:
                    status = get_json(base, '/warmup?status=1')
                    if any(job['peer'] == '-100123' and job['state'] == 'complete'
                           for job in status['jobs']):
                        break
                    threading.Event().wait(0.01)
                latest = get_json(base, '/channel?peer=-100123&page=1&size=2')
                self.assertEqual(1200, latest['videos'][0]['msg'])

    def test_removed_account_channel_stops_background_history_scan(self):
        with load_server('tg_stream_removed_warmup_test') as mod:
            mod.client.messages = [FakeMessage(index) for index in range(1000, 750, -1)]
            state_path = os.path.join(mod.DATA, 'account-channels.json')
            with open(state_path, 'w', encoding='utf-8') as fh:
                json.dump({'channels': [{'peer': '-100123'}]}, fh)
            mod.client.hold_older_history = True
            try:
                with serve(mod) as base:
                    get_json(base, '/warmup')
                    self.assertTrue(mod.client.older_history.wait(2))
                    with open(state_path, 'w', encoding='utf-8') as fh:
                        json.dump({'channels': []}, fh)
                    reconciled = get_json(base, '/warmup')
                    self.assertEqual([], reconciled['scheduled'])
                    self.assertEqual([], reconciled['jobs'], 'removed channels must leave the warmup queue')
                    retained = mod._read_history_cache('-100123')
                    self.assertEqual(100, len(retained['videos']),
                                     'removing a channel must keep its already warmed metadata')
                    self.assertFalse(retained['complete'], 'cancelled scans must remain resumable if re-added')
                    count = len(mod.client.message_calls)
                    mod.client.release_history.set()
                    self.assertEqual([], get_json(base, '/warmup?status=1')['jobs'])
                    self.assertEqual(count, len(mod.client.message_calls))
            finally:
                mod.client.release_history.set()

    def test_channel_timeout_returns_promptly_and_next_channel_stays_usable(self):
        with load_server('tg_stream_http_timeout_recovery_test') as mod:
            mod.client.dialogs.append(FakeDialog('-100456', '可用频道'))
            original = mod.client.get_messages
            cancelled = threading.Event()

            async def get_messages(ent, **kwargs):
                if str(ent.id) == '-100123':
                    try:
                        await asyncio.Future()
                    finally:
                        cancelled.set()
                return await original(ent, **kwargs)

            mod.client.get_messages = get_messages
            with serve(mod) as base, mock.patch.object(mod, '_CHANNEL_REQUEST_TIMEOUT', 0.05, create=True):
                with self.assertRaises(urllib.error.HTTPError) as raised:
                    get_json(base, '/channel?peer=-100123&page=1&size=2', timeout=0.5)
                self.assertEqual(504, raised.exception.code)
                raised.exception.close()
                self.assertTrue(cancelled.wait(0.5))
                recovered = get_json(base, '/channel?peer=-100456&page=1&size=2')
                self.assertEqual([1000, 999], [row['msg'] for row in recovered['videos']])

    def test_timed_out_http_work_is_cancelled_instead_of_running_in_background(self):
        with load_server('tg_stream_timeout_cancel_test') as mod:
            started = threading.Event()
            cancelled = threading.Event()
            errors = []

            async def pending_request():
                started.set()
                try:
                    await asyncio.Future()
                finally:
                    cancelled.set()

            def invoke():
                try:
                    mod.run(pending_request(), timeout=0.05)
                except Exception as exc:
                    errors.append(exc)

            with serve(mod):
                worker = threading.Thread(target=invoke, daemon=True)
                worker.start()
                self.assertTrue(started.wait(1), 'request coroutine did not start')
                worker.join(timeout=1)
                self.assertFalse(worker.is_alive(), 'caller should return after its timeout')
                self.assertTrue(errors, 'timed-out request should report an error')
                self.assertTrue(cancelled.wait(1), 'timed-out coroutine must be cancelled')

    def test_repeated_http_ranges_reuse_video_message_metadata(self):
        with load_server('tg_stream_media_info_cache_test') as mod:
            class OneChunkStream(object):
                def __init__(self, size):
                    self.size = size
                    self.sent = False

                def __aiter__(self):
                    return self

                async def __anext__(self):
                    if self.sent:
                        raise StopAsyncIteration
                    self.sent = True
                    return b'x' * self.size

                async def close(self):
                    return None

            mod.client.iter_download = lambda media, **kwargs: OneChunkStream(kwargs['request_size'])
            with serve(mod) as base:
                for _ in range(2):
                    request = urllib.request.Request(
                        base + '/stream?peer=-100123&msg=1000',
                        headers={'Range': 'bytes=0-0'})
                    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
                            request, timeout=5) as response:
                        self.assertEqual(206, response.status)
                        self.assertEqual(b'x', response.read())
            self.assertEqual(1, mod.client.media_info_calls,
                             'repeated player byte ranges must not refetch immutable message metadata')

    def test_warmup_yields_to_an_active_http_video_stream(self):
        with load_server('tg_stream_warmup_stream_priority_test') as mod:
            state_path = os.path.join(mod.DATA, 'account-channels.json')
            with open(state_path, 'w', encoding='utf-8') as fh:
                json.dump({'channels': [{'peer': '-100123'}]}, fh)
            stream_started = threading.Event()
            release_stream = threading.Event()

            class BlockingStream(object):
                def __init__(self, size):
                    self.size = size
                    self.sent = False

                def __aiter__(self):
                    return self

                async def __anext__(self):
                    if self.sent:
                        raise StopAsyncIteration
                    self.sent = True
                    stream_started.set()
                    await asyncio.to_thread(release_stream.wait, 5)
                    return b'x' * self.size

                async def close(self):
                    return None

            mod.client.iter_download = lambda media, **kwargs: BlockingStream(kwargs['request_size'])
            result = []
            with serve(mod) as base:
                def play_range():
                    request = urllib.request.Request(
                        base + '/stream?peer=-100123&msg=1000',
                        headers={'Range': 'bytes=0-0'})
                    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
                            request, timeout=5) as response:
                        result.append(response.read())

                player = threading.Thread(target=play_range, daemon=True)
                player.start()
                self.assertTrue(stream_started.wait(2), 'video stream did not reach Telegram download')
                get_json(base, '/warmup')
                threading.Event().wait(0.1)
                history_calls = [call for call in mod.client.message_calls if call[2] is not None]
                self.assertEqual([], history_calls,
                                 'background metadata scan must pause while playback is downloading')
                release_stream.set()
                player.join(timeout=2)
                self.assertFalse(player.is_alive())
                self.assertEqual([b'x'], result)
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline:
                    if any(call[2] is not None for call in mod.client.message_calls):
                        break
                    threading.Event().wait(0.01)
                self.assertTrue(any(call[2] is not None for call in mod.client.message_calls),
                                'warmup should resume after the foreground stream ends')
                wait_warmup_state(base, 'complete')
            release_stream.set()

    def test_read_block_aligns_unaligned_offset_for_telethon_direct_iterator(self):
        with load_server('tg_stream_aligned_iterator_test') as mod:
            source = patterned_bytes(1000001)
            media = types.SimpleNamespace(size=len(source))
            download = TelegramDownloadFake(source, memoryviews=True)
            mod.client.iter_download = download

            data = asyncio.run(mod.read_block(media, 36, 256 * 1024))

            self.assertEqual(source[36:36 + 256 * 1024], data)
            self.assertEqual(0, download.calls[0]['offset'],
                             'unaligned HTTP ranges should align the Telegram iterator and trim the prefix')
            self.assertTrue(all(stream.closed for stream in download.streams))

    def test_read_block_aligns_near_tail_to_full_telegram_request_boundary(self):
        with load_server('tg_stream_tail_request_alignment_test') as mod:
            source = patterned_bytes(4075923)
            media = types.SimpleNamespace(size=len(source))
            download = TelegramDownloadFake(source, memoryviews=True)
            mod.client.iter_download = download

            data = asyncio.run(mod.read_block(media, 4062863, 13060))

            self.assertEqual(source[4062863:4075923], data)
            self.assertEqual(3932160, download.calls[0]['offset'],
                             'tail iterators must align to the full Telegram request boundary')
            self.assertTrue(all(stream.closed for stream in download.streams))

    def test_read_block_preserves_arbitrary_offsets_bytes_and_memoryviews(self):
        with load_server('tg_stream_block_integrity_test') as mod:
            source = patterned_bytes(1000001)
            media = types.SimpleNamespace(size=len(source))
            for views in (False, True):
                download = TelegramDownloadFake(source, memoryviews=views)
                mod.client.iter_download = download
                for offset, size in ((0, 524288), (1, 524289), (4095, 262145),
                                     (4096, 1), (594094, 405907), (856238, 143763)):
                    with self.subTest(memoryviews=views, offset=offset, size=size):
                        data = asyncio.run(mod.read_block(media, offset, size))
                        self.assertEqual(source[offset:offset + size], data)
                self.assertTrue(all(stream.closed for stream in download.streams))
                self.assertTrue(all(offset % 4096 == 0 for offset, _ in download.wire_reads))

    def test_download_fake_rejects_aligned_but_illegal_telegram_limits(self):
        download = TelegramDownloadFake(b'x' * 100)
        media = types.SimpleNamespace(size=100)
        for size in (0, 4095, 12288, 143360, 405504, 524289, 1048576):
            with self.subTest(request_size=size), self.assertRaises(ValueError):
                download(media, offset=0, request_size=size, chunk_size=size, file_size=100)
        for size in (4096, 8192, 65536, 131072, 262144, 524288):
            stream = download(media, offset=1, request_size=size, chunk_size=size, file_size=100)
            asyncio.run(stream.close())

    def test_http_ranges_preserve_every_byte_across_seek_and_tail_boundaries(self):
        with load_server('tg_stream_http_integrity_test') as mod:
            source = patterned_bytes(1000001)
            mod.client.messages[0].video.size = len(source)
            with serve(mod) as base:
                for views in (False, True):
                    download = TelegramDownloadFake(source, memoryviews=views)
                    mod.client.iter_download = download
                    for header, start, end in (
                            ('bytes=0-524287', 0, 524287),
                            ('bytes=1-800003', 1, 800003),
                            ('bytes=4095-266240', 4095, 266240),
                            ('bytes=594094-', 594094, 1000000),
                            ('bytes=856238-', 856238, 1000000),
                            ('bytes=-405907', 594094, 1000000),
                            ('bytes=1000000-1000000', 1000000, 1000000)):
                        with self.subTest(memoryviews=views, range=header):
                            request = urllib.request.Request(
                                base + '/stream?peer=-100123&msg=1000',
                                headers={'Range': header})
                            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
                                    request, timeout=2) as response:
                                self.assertEqual(206, response.status)
                                self.assertEqual('bytes %d-%d/%d' % (start, end, len(source)),
                                                 response.headers['Content-Range'])
                                self.assertEqual(end - start + 1, int(response.headers['Content-Length']))
                                self.assertEqual(source[start:end + 1], response.read())
                    wait_until(lambda: all(stream.closed for stream in download.streams),
                               'range download iterator was not closed')

    def test_short_and_empty_downloads_close_without_polluting_http_body(self):
        for short_length in (0, 137):
            with self.subTest(short_length=short_length), load_server('tg_stream_short_test') as mod:
                source = patterned_bytes(600000)
                mod.client.messages[0].video.size = len(source)
                download = TelegramDownloadFake(
                    source, memoryviews=True, fault=lambda offset, data: data[:short_length])
                mod.client.iter_download = download
                with serve(mod) as base:
                    request = urllib.request.Request(
                        base + '/stream?peer=-100123&msg=1000', headers={'Range': 'bytes=7-500006'})
                    started = time.monotonic()
                    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
                            request, timeout=1) as response:
                        with self.assertRaises(http.client.IncompleteRead) as raised:
                            response.read()
                        self.assertEqual(b'', raised.exception.partial,
                                         'never write partial blocks or a second HTTP error into video data')
                    self.assertLess(time.monotonic() - started, 1)
                    wait_until(lambda: not mod._active_streams, 'short response leaked active stream')
                    self.assertTrue(all(stream.closed for stream in download.streams))
                    self.assertEqual(b'ok', urllib.request.build_opener(
                        urllib.request.ProxyHandler({})).open(base + '/health', timeout=1).read())

    def test_http_range_uses_independent_download_iterators_and_head_reads_nothing(self):
        with load_server('tg_stream_independent_download_test') as mod:
            source = patterned_bytes(1000001)
            mod.client.messages[0].video.size = len(source)
            download = TelegramDownloadFake(source, memoryviews=True)
            mod.client.iter_download = download
            with serve(mod) as base:
                request = urllib.request.Request(
                    base + '/stream?peer=-100123&msg=1000',
                    headers={'Range': 'bytes=36-800035'})
                with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
                        request, timeout=2) as response:
                    self.assertEqual(source[36:800036], response.read())
                wait_until(lambda: not mod._active_streams, 'completed request leaked active stream')
                self.assertEqual(4, len(download.calls),
                                 'a range larger than the prefetch window must use disjoint block iterators')
                self.assertEqual([0, 262144, 524288, 786432],
                                 [call['offset'] for call in download.calls],
                                 'unaligned HTTP starts should use 4 KiB-aligned Telegram iterators')
                self.assertTrue(all(stream.closed for stream in download.streams))
                head = urllib.request.Request(
                    base + '/stream?peer=-100123&msg=1000', method='HEAD',
                    headers={'Range': 'bytes=36-800035'})
                with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
                        head, timeout=2) as response:
                    self.assertEqual(800000, int(response.headers['Content-Length']))
                    self.assertEqual(b'', response.read())
                self.assertEqual(4, len(download.calls), 'HEAD must not start a media download')

    def test_one_http_range_prefetches_multiple_telegram_chunks(self):
        with load_server('tg_stream_parallel_prefetch_test') as mod:
            source = patterned_bytes(4 * 1024 * 1024)
            mod.client.messages[0].video.size = len(source)
            active = [0]
            maximum = [0]

            async def delayed_read(_offset):
                active[0] += 1
                maximum[0] = max(maximum[0], active[0])
                try:
                    await asyncio.sleep(0.05)
                finally:
                    active[0] -= 1

            download = TelegramDownloadFake(source, memoryviews=True, before_read=delayed_read)
            mod.client.iter_download = download
            with serve(mod) as base:
                request = urllib.request.Request(
                    base + '/stream?peer=-100123&msg=1000',
                    headers={'Range': 'bytes=0-%d' % (2 * 1024 * 1024 - 1)})
                with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
                        request, timeout=5) as response:
                    self.assertEqual(source[:2 * 1024 * 1024], response.read())
                wait_until(lambda: not mod._active_streams, 'completed range leaked active stream')
            self.assertGreaterEqual(maximum[0], 2,
                                    'one HTTP Range must have multiple MTProto chunks in flight')
            self.assertLessEqual(maximum[0], mod._STREAM_PREFETCH_BLOCKS,
                                 'the prefetch window must remain bounded')
            self.assertEqual(8, len(download.calls),
                             'the full range should be scheduled in 256 KiB blocks')
            self.assertTrue(all(stream.closed for stream in download.streams))

    def test_initial_concurrent_ranges_share_one_metadata_lookup(self):
        with load_server('tg_stream_concurrent_info_test') as mod:
            source = patterned_bytes(600000)
            mod.client.messages[0].video.size = len(source)
            mod.client.iter_download = TelegramDownloadFake(source, memoryviews=True)
            original = mod.client.get_messages
            started = threading.Event()
            release = threading.Event()
            entries = []

            async def slow_metadata(ent, **kwargs):
                if kwargs.get('ids'):
                    entries.append(kwargs['ids'])
                    started.set()
                    await asyncio.to_thread(release.wait, 2)
                return await original(ent, **kwargs)

            mod.client.get_messages = slow_metadata
            results, errors = [], []
            with serve(mod) as base:
                def fetch(start):
                    try:
                        request = urllib.request.Request(
                            base + '/stream?peer=-100123&msg=1000',
                            headers={'Range': 'bytes=%d-%d' % (start, start + 100)})
                        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
                                request, timeout=3) as response:
                            results.append((start, response.read()))
                    except Exception as exc:
                        errors.append(exc)

                players = [threading.Thread(target=fetch, args=(start,), daemon=True)
                           for start in (1, 4095)]
                try:
                    players[0].start()
                    self.assertTrue(started.wait(1))
                    players[1].start()
                    wait_until(lambda: mod._active_streams.get('-100123') == 2,
                               'second HTTP stream did not start')
                    # Allow the second handler to submit its metadata coroutine after
                    # begin_stream returns; a zero-delay loop barrier can race that thread.
                    mod.run(asyncio.sleep(0.05), timeout=1)
                finally:
                    release.set()
                    for player in players:
                        if player.ident:
                            player.join(timeout=3)
                self.assertFalse(errors, errors)
                self.assertEqual([(start, source[start:start + 101]) for start in (1, 4095)],
                                 sorted(results))
                wait_until(lambda: not mod._active_streams, 'concurrent stream count leaked')
            self.assertEqual(1, len(entries), 'cold concurrent byte ranges must coalesce metadata RPCs')

    def test_client_reset_releases_stream_count_and_resumes_warmup(self):
        with load_server('tg_stream_reset_test') as mod:
            source = patterned_bytes(1000001)
            mod.client.messages = [FakeMessage(1000)]
            mod.client.messages[0].video.size = len(source)
            with open(os.path.join(mod.DATA, 'account-channels.json'), 'w', encoding='utf-8') as fh:
                json.dump({'channels': [{'peer': '-100123'}]}, fh)
            read_started = threading.Event()
            release = threading.Event()

            async def block_first_read(offset):
                if not read_started.is_set():
                    read_started.set()
                    await asyncio.to_thread(release.wait, 3)

            download = TelegramDownloadFake(source, before_read=block_first_read)
            mod.client.iter_download = download
            with serve(mod) as base:
                port = int(base.rsplit(':', 1)[1])
                connection = http.client.HTTPConnection('127.0.0.1', port, timeout=2)
                try:
                    connection.request('GET', '/stream?peer=-100123&msg=1000',
                                       headers={'Range': 'bytes=1-'})
                    transport = connection.sock
                    self.assertTrue(read_started.wait(1))
                    response = connection.getresponse()
                    self.assertEqual(206, response.status)
                    self.assertEqual(1, mod._active_streams.get('-100123'))
                    get_json(base, '/warmup')
                    threading.Event().wait(0.1)
                    self.assertFalse(any(row[2] is not None for row in mod.client.message_calls))
                    # Force a real TCP reset instead of relying on kernel send-buffer capacity.
                    transport.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER,
                                         struct.pack('hh' if os.name == 'nt' else 'ii', 1, 0))
                    connection.close()
                    response.close()
                finally:
                    release.set()
                    connection.close()
                wait_until(lambda: not mod._active_streams, 'client reset leaked active stream')
                wait_warmup_state(base, 'complete')
                self.assertTrue(all(stream.closed for stream in download.streams))
                self.assertTrue(any(row[2] is not None for row in mod.client.message_calls))

    def test_ready_gate_opens_only_after_connect(self):
        with load_server('tg_stream_ready_test') as mod:
            self.assertFalse(mod.wait_ready(0.01))
            mod.ready.set()
            self.assertTrue(mod.wait_ready(0.01))

    def test_account_list_caches_entity_for_channel_page(self):
        with load_server('tg_stream_cache_test') as mod:
            mod.client.fail_get_entity = True
            dialogs = asyncio.run(mod.channels(10))
            self.assertEqual(1, len(dialogs))
            videos, has_more = asyncio.run(mod.channel_page(dialogs[0]['peer'], 1, 48))
            self.assertEqual(48, len(videos))
            self.assertTrue(has_more)
            self.assertEqual(0, mod.client.entity_calls)

    def test_channels_endpoint_limit_zero_returns_all_selectable_channels(self):
        with load_server('tg_stream_all_channels_test') as mod:
            mod.client.dialogs = [
                FakeDialog(str(-300000 - index), '账号频道 %d' % index)
                for index in range(65)
            ]
            mod.ready.set()
            server = mod.ThreadingHTTPServer(('127.0.0.1', 0), mod.Handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with mock.patch.object(mod, 'run', side_effect=lambda coro, timeout=90: asyncio.run(coro)):
                    url = 'http://127.0.0.1:%d/channels?limit=0' % server.server_port
                    with urllib.request.urlopen(url, timeout=5) as response:
                        data = json.loads(response.read().decode('utf-8'))
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

            self.assertEqual(65, len(data['channels']))
            self.assertEqual('账号频道 64', data['channels'][-1]['title'])

    def test_channel_picker_limit_counts_channels_not_all_dialogs(self):
        with load_server('tg_stream_dialog_limit_test') as mod:
            channels = [FakeDialog(str(-100000 - index), '频道 %d' % index) for index in range(37)]
            non_channels = [
                types.SimpleNamespace(id=8000 + index, name='私聊 %d' % index,
                                      is_channel=False, is_group=False, entity=None)
                for index in range(3)
            ]
            later_channels = [FakeDialog(str(-200000 - index), '后续频道 %d' % index) for index in range(8)]
            mod.client.dialogs = channels + non_channels + later_channels

            rows = asyncio.run(mod.channels(40))

            self.assertEqual(40, len(rows))
            self.assertEqual(['频道 0', '频道 36', '后续频道 0'], [rows[0]['title'], rows[36]['title'], rows[37]['title']])
            self.assertEqual('-200002', rows[-1]['peer'])

    def test_query_int_reads_first_query_value(self):
        with load_server('tg_stream_query_test') as mod:
            self.assertEqual(2, mod._query_int({'page': ['2']}, 'page', 1, 1, 100))
            self.assertEqual(1, mod._query_int({}, 'page', 1, 1, 100))
            self.assertEqual(48, mod._query_int({'size': ['48']}, 'size', 48, 1, 200))
            self.assertEqual(800, mod._query_int({'limit': ['800']}, 'limit', 400, 1, 2000))

    def test_thumbnail_and_avatar_bytes_are_downloaded(self):
        with load_server('tg_stream_thumb_test') as mod:
            thumb = asyncio.run(mod.thumb_bytes('-100123', 42))
            self.assertTrue(thumb.startswith(b'\xff\xd8\xff'))
            photo = asyncio.run(mod.chat_photo_bytes('-100123'))
            self.assertTrue(photo.startswith(b'\xff\xd8\xff'))

    def test_channel_pages_skip_sparse_non_video_messages_without_gaps(self):
        with load_server('tg_stream_sparse_more_test') as mod:
            messages = [
                FakeMessage(1000, video=True),
                *[FakeMessage(999 - index, video=False) for index in range(70)],
                FakeMessage(929, video=True),
                *[FakeMessage(928 - index, video=False) for index in range(70)],
                FakeMessage(858, video=True),
            ]
            calls = []

            async def get_sparse_messages(_ent, limit=None, ids=None, offset_id=0, filter=None):
                calls.append((limit, offset_id))
                rows = [message for message in messages if not offset_id or message.id < offset_id]
                return rows[:limit]

            mod.client.get_messages = get_sparse_messages
            first, more1 = asyncio.run(mod.channel_page('-100123', 1, 1))
            second, more2 = asyncio.run(mod.channel_page('-100123', 2, 1))
            third, more3 = asyncio.run(mod.channel_page('-100123', 3, 1))

            self.assertEqual([1000, 929, 858], [first[0]['msg'], second[0]['msg'], third[0]['msg']])
            self.assertEqual([True, True, False], [more1, more2, more3])
            self.assertTrue(any(offset_id > 0 for _, offset_id in calls), calls)

    def test_channel_page_continues_after_37_videos_from_short_nonterminal_batch(self):
        with load_server('tg_stream_short_batch_test') as mod:
            messages = [
                FakeMessage(1000 - index, video=index < 37 or 68 <= index < 80)
                for index in range(160)
            ]
            calls = []

            async def get_short_batch(_ent, limit=None, ids=None, offset_id=0, filter=None):
                calls.append(offset_id)
                rows = [message for message in messages if not offset_id or message.id < offset_id]
                # Old path asked for 68 messages and found only 37 videos; more history exists.
                return rows[:68] if not offset_id else rows[:limit]

            mod.client.get_messages = get_short_batch
            videos, has_more = asyncio.run(mod.channel_page('-100123', 1, 48))

            self.assertEqual(48, len(videos))
            self.assertEqual([1000, 999], [video['msg'] for video in videos[:2]])
            self.assertTrue(has_more)
            self.assertEqual([0, 933], calls)

    def test_channel_page_reports_more_and_extracts_username(self):
        with load_server('tg_stream_more_test') as mod:
            videos, has_more = asyncio.run(mod.channel_page('-100123', 1, 2))
            self.assertEqual(2, len(videos))
            self.assertTrue(has_more)
            self.assertEqual('https://t.me/-100123/1000', videos[0]['link'])
            self.assertEqual('测试频道', videos[0]['source_title'])
        self.assertEqual('durov', mod.extract_username('https://t.me/durov'))
        self.assertEqual('durov', mod.extract_username('@durov'))
        self.assertEqual('durov', mod.extract_username('durov'))
        self.assertEqual('', mod.extract_username('https://example.com/durov'))


if __name__ == '__main__':
    unittest.main(verbosity=2)
