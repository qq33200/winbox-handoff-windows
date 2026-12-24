#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# 本文件只提供通用技术实现：造铲子，不评判用它挖什么。
# 不因名称、标题、描述等文字信息判定内容或用途；用途与判断权归使用者。
"""TG 频道源随包 MTProto 流服务：给 WinBox 播放器提供带 Range 的本地 HTTP 地址。

只使用随 PY 一起部署的 tgpy/ 依赖与 tg-channel-data/tg-mtproto-config.json；
不读取 Telegram 桌面客户端目录，也不写配置。会话文件等同账号凭据，保持在本地。
"""

import asyncio
import io
from collections import OrderedDict
import json
import os
import re
import sys
import tempfile
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(ROOT, 'tg-channel-data')
CONFIG_PATH = os.path.join(DATA, 'tg-mtproto-config.json')
sys.path.insert(0, os.path.join(ROOT, 'tgpy'))

from telethon import TelegramClient  # noqa: E402
from telethon.tl import functions, types  # noqa: E402

with open(CONFIG_PATH, encoding='utf-8-sig') as _fh:
    _cfg = json.load(_fh)
_proxy = str(_cfg.get('proxy') or '').strip()
_proxy_arg = None
if _proxy:
    if '://' not in _proxy:
        _proxy = 'socks5://' + _proxy
    u = urllib.parse.urlsplit(_proxy)
    _proxy_arg = (u.scheme, u.hostname, int(u.port or 0))

client = TelegramClient(
    str(_cfg['session']), int(_cfg['api_id']), str(_cfg['api_hash']), proxy=_proxy_arg)
loop = asyncio.new_event_loop()
ready = threading.Event()
_entity_cache = {}
_media_info_cache = OrderedDict()
_media_info_tasks = {}
_MEDIA_INFO_CACHE_LIMIT = 256
_warmup_tasks = {}
_warmup_jobs = {}
_foreground_requests = {}
_active_streams = {}
_warmup_semaphore = asyncio.Semaphore(1)
_WARMUP_BATCH_SIZE = 100
_WARMUP_YIELD_SECONDS = 0.05
_CHANNEL_REQUEST_TIMEOUT = 15
# Keep HTTP blocks at 256 KiB for stable Telegram tail requests. The final
# HTTP block can be shorter; read_block fetches a full aligned Telegram chunk
# and the HTTP handler only writes the requested byte count.
_STREAM_BLOCK_SIZE = 256 * 1024
_STREAM_PREFETCH_BLOCKS = 4
_TELEGRAM_REQUEST_SIZE = 256 * 1024
_TELEGRAM_MIN_REQUEST_SIZE = 4096


def wait_ready(timeout=30):
    return ready.wait(timeout)


def _log_error(kind, exc):
    try:
        path = os.path.join(DATA, 'tg-stream-server.log')
        with open(path, 'a', encoding='utf-8') as fh:
            fh.write('%s %s %s: %s\n' % (
                time.strftime('%Y-%m-%dT%H:%M:%S'), kind,
                type(exc).__name__, str(exc)[:500]))
    except Exception:
        pass


def run(coro, timeout=90):
    future = asyncio.run_coroutine_threadsafe(coro, loop)
    try:
        return future.result(timeout=timeout)
    except TimeoutError:
        # A caller timeout must not leave Telegram work competing with later calls.
        future.cancel()
        raise


async def entity(peer):
    key = str(peer)
    cached = _entity_cache.get(key)
    if cached is not None:
        return cached
    target = int(key) if key.lstrip('-').isdigit() else key
    try:
        found = await client.get_entity(target)
    except Exception as first_error:
        found = None
        async for dialog in client.iter_dialogs(limit=1000):
            if str(dialog.id) == key:
                found = getattr(dialog, 'entity', None)
                break
        if found is None:
            raise first_error
    _entity_cache[key] = found
    return found


def _int(value, default, low, high):
    try:
        return max(low, min(high, int(value)))
    except Exception:
        return default


def _query_int(query, key, default, low, high):
    """解析 query 参数里的整数：urllib 的 parse_qs 返回的是列表。"""
    values = query.get(key) or []
    raw = values[0] if values else default
    return _int(raw, default, low, high)


def parse_range(hdr, total):
    if not hdr:
        return 0, total - 1, 200
    m = re.match(r'^\s*bytes\s*=\s*(\d*)\s*-\s*(\d*)\s*$', hdr.strip())
    if not m:
        return None
    a, b = m.group(1), m.group(2)
    if not a and not b:
        return None
    if not a:
        n = int(b)
        return (max(0, total - n), total - 1, 206) if n > 0 else None
    start = int(a)
    end = int(b) if b else total - 1
    end = min(end, total - 1)
    return (start, end, 206) if start <= end and start < total else None


def _finish_media_info_task(key, task):
    if _media_info_tasks.get(key) is task:
        _media_info_tasks.pop(key, None)
    if not task.cancelled():
        # Mark an exception as retrieved even if every HTTP waiter disconnected;
        # awaiting this task still raises the original exception for live callers.
        task.exception()


async def _load_media_info(peer, msg, key):
    ent = await entity(peer)
    messages = await client.get_messages(ent, ids=[int(msg)])
    if not messages:
        return None
    obj = messages[0]
    media = getattr(obj, 'video', None) or getattr(obj, 'document', None)
    if not media:
        return None
    mime = getattr(media, 'mime_type', '') or 'video/mp4'
    if not mime.startswith('video/'):
        return None
    name = getattr(media, 'name', '') or getattr(media, 'file_name', '') or ('tg-%s.mp4' % msg)
    result = (obj, media, int(getattr(media, 'size', 0) or 0), mime, name)
    _media_info_cache[key] = result
    _media_info_cache.move_to_end(key)
    while len(_media_info_cache) > _MEDIA_INFO_CACHE_LIMIT:
        _media_info_cache.popitem(last=False)
    return result


async def media_info(peer, msg):
    key = (str(peer), int(msg))
    cached = _media_info_cache.get(key)
    if cached is not None:
        _media_info_cache.move_to_end(key)
        return cached

    task = _media_info_tasks.get(key)
    if task is None:
        task = asyncio.create_task(_load_media_info(peer, msg, key))
        _media_info_tasks[key] = task
        task.add_done_callback(lambda finished, cache_key=key:
                               _finish_media_info_task(cache_key, finished))
    # A disconnected HTTP waiter must not cancel the shared metadata RPC needed
    # by other byte ranges; the completion callback owns in-flight cleanup.
    return await asyncio.shield(task)


async def begin_stream(peer):
    key = str(peer)
    _active_streams[key] = _active_streams.get(key, 0) + 1


async def end_stream(peer):
    key = str(peer)
    remaining = _active_streams.get(key, 1) - 1
    if remaining > 0:
        _active_streams[key] = remaining
    else:
        _active_streams.pop(key, None)


async def channels(limit):
    rows = []
    async for dialog in client.iter_dialogs():
        if not (getattr(dialog, 'is_channel', False) or getattr(dialog, 'is_group', False)):
            continue
        key = str(dialog.id)
        entity_obj = getattr(dialog, 'entity', None)
        if entity_obj is not None:
            _entity_cache[key] = entity_obj
        rows.append({'peer': key, 'title': str(dialog.name or ('账号频道 %s' % dialog.id))})
        # limit is the number of selectable channels/groups, not all dialogs.
        if limit is not None and len(rows) >= limit:
            break
    return rows


def media_name(media):
    """视频/文档的显示名：文件名可能藏在 attributes 里。"""
    name = getattr(media, 'name', '') or getattr(media, 'file_name', '') or getattr(media, 'title', '')
    if not name:
        for attr in getattr(media, 'attributes', None) or []:
            value = getattr(attr, 'file_name', '') or getattr(attr, 'title', '')
            if value:
                name = value
                break
    return str(name or '')


def _video_row(target, ent, message):
    message_id = int(getattr(message, 'id', 0) or 0)
    if message_id <= 0:
        return None
    media = getattr(message, 'video', None) or getattr(message, 'document', None)
    if not media or not str(getattr(media, 'mime_type', '') or '').startswith('video/'):
        return None
    caption = str(getattr(message, 'text', '') or '').strip()
    name = caption or media_name(media)
    date_text = ''
    stamp = getattr(message, 'date', None)
    if stamp is not None:
        try:
            date_text = time.strftime('%Y-%m-%d', time.localtime(stamp.timestamp()))
        except Exception:
            date_text = ''
    return {
        'mt': True, 'peer': str(target), 'msg': message_id,
        'title': (name or ('Telegram 视频 #%s' % message_id))[:120],
        'overview': caption or name,
        'source_title': str(getattr(ent, 'title', '') or ''),
        'duration_seconds': int(getattr(media, 'duration', 0) or 0),
        'date_text': date_text,
        'link': 'https://t.me/%s/%s' % (target, message_id),
    }


def _history_cache_path(peer):
    safe = re.sub(r'[^A-Za-z0-9_.-]', '_', str(peer))
    folder = os.path.join(DATA, 'cache')
    os.makedirs(folder, exist_ok=True)
    return os.path.join(folder, 'channel-history-%s.json' % safe)


def _read_history_cache(peer):
    try:
        with open(_history_cache_path(peer), 'r', encoding='utf-8') as fh:
            data = json.load(fh)
        if isinstance(data, dict) and isinstance(data.get('videos'), list):
            data['videos'].sort(key=lambda row: int(row.get('msg') or 0), reverse=True)
            return data
    except Exception:
        pass
    return {'videos': [], 'complete': False, 'last_id': 0}


def _write_history_cache(peer, videos, complete, last_id, refresh_floor=0):
    path = _history_cache_path(peer)
    fd, tmp = tempfile.mkstemp(prefix='.channel-history-', suffix='.tmp', dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as fh:
            json.dump({'videos': videos, 'complete': bool(complete), 'last_id': int(last_id or 0),
                       'refresh_floor': int(refresh_floor or 0), 'updated_at': time.time()},
                      fh, ensure_ascii=False)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


async def _read_history_cache_async(peer):
    return await asyncio.get_running_loop().run_in_executor(None, _read_history_cache, peer)


async def _write_history_cache_async(peer, videos, complete, last_id, refresh_floor=0):
    await asyncio.get_running_loop().run_in_executor(
        None, _write_history_cache, peer, videos, complete, last_id, refresh_floor)


async def warm_channel(peer):
    async with _warmup_semaphore:
        await _warm_channel_once(peer)


async def _warm_channel_once(peer):
    key = str(peer)
    status = _warmup_jobs.setdefault(key, {'peer': key, 'state': 'queued', 'videos': 0})
    try:
        cached = await _read_history_cache_async(key)
        rows = list(cached.get('videos') or [])
        seen = {int(row.get('msg') or 0) for row in rows if isinstance(row, dict)}
        complete_cache = bool(cached.get('complete'))
        refresh_floor = int(cached.get('refresh_floor') or 0) if complete_cache else 0
        refresh_until_id = (refresh_floor or max(seen, default=0)) if complete_cache else 0
        # Preserve the original boundary across interrupted incremental scans;
        # the largest newly saved ID is not proof that the gap below it is filled.
        offset_id = (int(cached.get('last_id') or 0)
                     if not complete_cache or refresh_floor else 0)
        ent = await entity(key)
        status['state'] = 'running'
        while True:
            # Background history reads yield to both page navigation and actual playback.
            while any(_foreground_requests.values()) or any(_active_streams.values()):
                await asyncio.sleep(_WARMUP_YIELD_SECONDS)
            messages = await client.get_messages(
                ent, limit=_WARMUP_BATCH_SIZE, offset_id=offset_id,
                filter=types.InputMessagesFilterVideo())
            if not messages:
                rows.sort(key=lambda row: int(row.get('msg') or 0), reverse=True)
                await _write_history_cache_async(key, rows, True, 0)
                status.update({'state': 'complete', 'videos': len(rows)})
                return
            saw_cached_video = False
            for message in messages:
                message_id = int(getattr(message, 'id', 0) or 0)
                if complete_cache and refresh_until_id and message_id <= refresh_until_id:
                    saw_cached_video = True
                row = _video_row(key, ent, message)
                if row and row['msg'] not in seen and (not refresh_until_id or row['msg'] > refresh_until_id):
                    seen.add(row['msg'])
                    rows.append(row)
            rows.sort(key=lambda row: int(row.get('msg') or 0), reverse=True)
            if saw_cached_video:
                await _write_history_cache_async(key, rows, True, 0)
                status.update({'state': 'complete', 'videos': len(rows)})
                return
            next_offset = min((int(getattr(message, 'id', 0) or 0) for message in messages), default=0)
            if next_offset <= 0 or next_offset == offset_id:
                await _write_history_cache_async(key, rows, True, 0)
                status.update({'state': 'complete', 'videos': len(rows)})
                return
            offset_id = next_offset
            await _write_history_cache_async(key, rows, complete_cache, offset_id, refresh_until_id)
            status.update({'state': 'running', 'videos': len(rows)})
            await asyncio.sleep(_WARMUP_YIELD_SECONDS)
    except asyncio.CancelledError:
        status['state'] = 'paused'
        raise
    except Exception as exc:
        status.update({'state': 'failed', 'error': '%s: %s' % (type(exc).__name__, str(exc)[:240])})
        _log_error('warmup', exc)


async def start_warmup():
    path = os.path.join(DATA, 'account-channels.json')
    try:
        with open(path, 'r', encoding='utf-8-sig') as fh:
            state = json.load(fh)
        rows = state.get('channels') if isinstance(state, dict) else state
    except Exception:
        rows = []
    peers = list(dict.fromkeys(str(row.get('peer') or '').strip() for row in (rows or [])
                               if isinstance(row, dict) and str(row.get('peer') or '').strip()))
    # Reconcile only the saved selection; removing a channel stops queued or
    # active work but deliberately retains its metadata for possible re-adding.
    removed = set(_warmup_tasks) - set(peers)
    cancelled = []
    for peer in removed:
        task = _warmup_tasks.pop(peer)
        if not task.done():
            task.cancel()
            cancelled.append(task)
    if cancelled:
        await asyncio.gather(*cancelled, return_exceptions=True)
    for peer in set(_warmup_jobs) - set(peers):
        _warmup_jobs.pop(peer, None)
    scheduled = []
    for peer in peers:
        current = _warmup_tasks.get(peer)
        if current is not None and not current.done():
            scheduled.append(peer)
            continue
        cached = await _read_history_cache_async(peer)
        _warmup_jobs[peer] = {'peer': peer, 'state': 'queued', 'videos': len(cached.get('videos') or [])}
        task = asyncio.create_task(warm_channel(peer))
        _warmup_tasks[peer] = task
        scheduled.append(peer)
    return {'scheduled': scheduled, 'jobs': warmup_status()}


def warmup_status():
    return [dict(_warmup_jobs[key]) for key in sorted(_warmup_jobs)]


async def get_warmup_status():
    return warmup_status()


async def channel_page(peer, page, size):
    key = str(peer)
    target = int(key) if key.lstrip('-').isdigit() else key
    _foreground_requests[key] = _foreground_requests.get(key, 0) + 1
    try:
        cached = await _read_history_cache_async(key)
        if cached.get('complete') or len(cached['videos']) > page * size:
            rows = sorted(cached['videos'], key=lambda row: int(row.get('msg') or 0), reverse=True)
            start = (page - 1) * size
            return rows[start:start + size], start + size < len(rows)

        ent = await entity(key)
        need = size * page
        batch_size = max(100, size)
        offset_id = 0
        seen_ids = set()
        rows = []
        # Server-side filter prevents text-only history from consuming local requests.
        while len(rows) <= need:
            messages = await client.get_messages(
                ent, limit=batch_size, offset_id=offset_id,
                filter=types.InputMessagesFilterVideo())
            if not messages:
                break
            for message in messages:
                row = _video_row(target, ent, message)
                if row and row['msg'] not in seen_ids:
                    seen_ids.add(row['msg'])
                    rows.append(row)
                if len(rows) > need:
                    break
            if len(rows) > need:
                break
            next_offset_id = min((int(getattr(message, 'id', 0) or 0) for message in messages), default=0)
            if next_offset_id <= 0 or next_offset_id == offset_id:
                break
            offset_id = next_offset_id
        rows.sort(key=lambda row: row['msg'], reverse=True)
        has_more = len(rows) > need
        start = (page - 1) * size
        return rows[start:start + size], has_more
    finally:
        remaining = _foreground_requests.get(key, 1) - 1
        if remaining > 0:
            _foreground_requests[key] = remaining
        else:
            _foreground_requests.pop(key, None)


def extract_username(value):
    text = str(value or '').strip().split('?')[0].split('#')[0]
    match = re.search(r'(?:t\.me|telegram\.me|telegram\.dog|telesco\.pe)/([A-Za-z0-9_]{3,32})', text)
    if match:
        return match.group(1)
    match = re.fullmatch(r'@?([A-Za-z][A-Za-z0-9_]{3,31})', text)
    if match:
        return match.group(1)
    return ''


async def resolve_channel(link):
    raw = str(link or '').strip()
    if raw.lstrip('-').isdigit():
        ent = await client.get_entity(int(raw))
        return {'peer': str(ent.id),
                'title': str(getattr(ent, 'title', '') or raw),
                'username': str(getattr(ent, 'username', '') or '')}
    name = extract_username(raw)
    if not name:
        raise ValueError('无法识别频道名，请使用 t.me/频道名 或 @频道名')
    ent = await client.get_entity(name)
    return {'peer': str(ent.id),
            'title': str(getattr(ent, 'title', '') or name),
            'username': str(getattr(ent, 'username', '') or name)}


def _cache_path(kind, key):
    safe = re.sub(r'[^A-Za-z0-9_.-]', '_', str(key))
    folder = os.path.join(DATA, 'cache')
    os.makedirs(folder, exist_ok=True)
    return os.path.join(folder, '%s-%s.jpg' % (kind, safe))


async def _download(media, thumb=None):
    if media is None:
        return None
    buf = io.BytesIO()
    if thumb is None:
        result = await client.download_media(media, file=buf)
    else:
        result = await client.download_media(media, file=buf, thumb=thumb)
    data = buf.getvalue()
    if not data and isinstance(result, (bytes, bytearray)):
        data = bytes(result)
    if not data:
        _log_error('download-empty', ValueError('media=%s thumb=%s' % (type(media).__name__, thumb)))
    return data or None


async def thumb_bytes(peer, msg):
    ent = await entity(peer)
    messages = await client.get_messages(ent, ids=[int(msg)])
    if not messages:
        raise ValueError('消息不存在')
    obj = messages[0]
    document = getattr(obj, 'video', None) or getattr(obj, 'document', None)
    if document is not None:
        for size in (-1, 0):
            try:
                data = await _download(document, thumb=size)
            except Exception as exc:
                _log_error('thumb', exc)
                data = None
            if data:
                return data
    thumb = getattr(obj, 'thumb', None)
    if thumb is None:
        raise ValueError('这条消息没有缩略图')
    data = await _download(thumb)
    if not data:
        raise ValueError('缩略图下载失败')
    return data


async def _full_photo(ent):
    """频道实体里的照片常常只有裁剪尺寸，需要拉完整频道信息才能拿到原图。"""
    photo = getattr(ent, 'photo', None)
    if photo is None:
        return None
    inner = getattr(photo, 'photo', photo)
    sizes = list(getattr(inner, 'sizes', None) or [])
    empty_types = tuple(x for x in (getattr(types, 'PhotoStrippedSize', None),
                                    getattr(types, 'PhotoSizeEmpty', None)) if x)
    usable = [x for x in sizes if not isinstance(x, empty_types)] if empty_types else sizes
    if usable:
        return inner
    try:
        full = await client(functions.channels.GetFullChannelRequest(ent))
        photo = getattr(full, 'photo', None)
        if photo is None:
            full_chat = getattr(full, 'full_chat', None)
            photo = getattr(full_chat, 'photo', None)
        if photo is not None:
            inner = getattr(photo, 'photo', photo)
            if getattr(inner, 'sizes', None):
                return inner
    except Exception as exc:
        _log_error('full_channel', exc)
    _log_error('photo', ValueError('sizes=%s usable=%d' % ([type(x).__name__ for x in sizes], len(usable))))
    return inner


async def chat_photo_bytes(peer):
    ent = await entity(peer)
    photo = await _full_photo(ent)
    if photo is None:
        raise ValueError('这个频道没有头像')
    data = await _download(photo)
    if not data:
        raise ValueError('头像下载失败')
    return data


async def read_block(media, offset, size):
    """Read an exact HTTP block from a 4 KiB-aligned Telegram iterator.

    Telegram tail seeks can reject an offset that is only 4 KiB-aligned but
    not aligned to the request part size. Align to the full 256 KiB request
    boundary, then trim the prefix locally to preserve the HTTP Range. The
    final HTTP block can still be shorter while Telethon's request size stays
    fixed at 256 KiB.
    """
    offset = int(offset)
    size = int(size)
    if size <= 0:
        return b''
    request_size = max(_TELEGRAM_MIN_REQUEST_SIZE, _TELEGRAM_REQUEST_SIZE)
    request_size -= request_size % _TELEGRAM_MIN_REQUEST_SIZE
    if request_size < _TELEGRAM_MIN_REQUEST_SIZE:
        request_size = _TELEGRAM_MIN_REQUEST_SIZE
    aligned_offset = offset - (offset % request_size)
    prefix_size = offset - aligned_offset
    wanted_size = prefix_size + size
    buf = bytearray()
    stream = client.iter_download(media, offset=aligned_offset, limit=None,
                                  chunk_size=request_size, request_size=request_size,
                                  file_size=getattr(media, 'size', None))
    try:
        async for chunk in stream:
            buf += chunk
            if len(buf) >= wanted_size:
                break
    finally:
        await stream.close()
    return bytes(buf[prefix_size:prefix_size + size])


async def open_range_window(media, offset, length):
    """Prefetch a bounded window using independent iterators per byte range.

    Never call __anext__ concurrently on one Telethon iterator: its request
    offset and internal buffer are mutable. Each task owns and closes a fresh
    iterator for a disjoint HTTP block; the handler awaits and writes results
    in order while later blocks download concurrently.
    """
    requests = []
    current = int(offset)
    remaining = int(length)
    for _ in range(_STREAM_PREFETCH_BLOCKS):
        if remaining <= 0:
            break
        # End the first block on the next Telegram request boundary so every
        # following iterator starts on a valid part offset. For bytes=36-, the
        # first HTTP block is 36 bytes shorter; later blocks stay exactly 256 KiB.
        misalignment = current % _TELEGRAM_REQUEST_SIZE
        block_limit = _STREAM_BLOCK_SIZE - misalignment if misalignment else _STREAM_BLOCK_SIZE
        size = min(block_limit, remaining)
        task = asyncio.create_task(read_block(media, current, size))
        requests.append((size, task))
        current += size
        remaining -= size
    return requests


async def await_range_block(task):
    return await task


async def close_range_window(requests):
    tasks = [task for _, task in requests]
    for task in tasks:
        if not task.done():
            task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, fmt, *args):
        pass

    def _err(self, code, msg):
        body = msg.encode('utf-8', 'replace')
        self.send_response(code)
        self.send_header('Content-Type', 'text/plain; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Connection', 'close')
        self.close_connection = True
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(body)

    def _json(self, obj):
        body = json.dumps(obj, ensure_ascii=False).encode('utf-8')
        self.send_response(200)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Connection', 'close')
        self.close_connection = True
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(body)

    def do_GET(self):
        u = urllib.parse.urlsplit(self.path)
        q = urllib.parse.parse_qs(u.query)
        if u.path == '/health':
            if not wait_ready(0.1):
                return self._err(503, 'connecting')
            body = b'ok'
            self.send_response(200)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Connection', 'close')
            self.close_connection = True
            self.end_headers()
            if self.command != 'HEAD':
                self.wfile.write(body)
            return
        if u.path == '/warmup':
            if not wait_ready(30):
                return self._err(503, 'MTProto 尚未连接')
            try:
                if (q.get('status') or [''])[0] == '1':
                    data = {'ok': True, 'jobs': run(get_warmup_status(), timeout=5)}
                else:
                    data = {'ok': True, **run(start_warmup(), timeout=5)}
                return self._json(data)
            except Exception as exc:
                _log_error('warmup-request', exc)
                return self._err(502, 'warmup failed: %s: %s' % (type(exc).__name__, exc))
        if u.path == '/channels':
            if not wait_ready(30):
                return self._err(503, 'MTProto 尚未连接')
            try:
                limit = _query_int(q, 'limit', 400, 0, 2000)
                return self._json({'ok': True,
                                   'channels': run(channels(None if limit == 0 else limit), timeout=120)})
            except Exception as exc:
                _log_error('channels', exc)
                return self._err(502, 'channels failed: %s: %s' % (type(exc).__name__, exc))
        if u.path == '/resolve':
            link = (q.get('link') or [''])[0]
            if not link:
                return self._err(400, 'need link')
            if not wait_ready(30):
                return self._err(503, 'MTProto 尚未连接')
            try:
                return self._json({'ok': True, 'channel': run(resolve_channel(link), timeout=90)})
            except Exception as exc:
                _log_error('resolve', exc)
                return self._err(502, 'resolve failed: %s: %s' % (type(exc).__name__, exc))
        if u.path in ('/thumb', '/chatpic'):
            peer = (q.get('peer') or [''])[0]
            msg = (q.get('msg') or [''])[0]
            if not peer:
                return self._err(400, 'need peer')
            if not wait_ready(30):
                return self._err(503, 'MTProto 尚未连接')
            kind = 'thumb' if u.path == '/thumb' else 'chatpic'
            key = '%s-%s' % (peer, msg) if kind == 'thumb' else peer
            path = _cache_path(kind + ('-lg' if kind == 'thumb' else ''), key)
            try:
                if os.path.isfile(path):
                    with open(path, 'rb') as fh:
                        data = fh.read()
                else:
                    if kind == 'thumb':
                        if not msg.isdigit():
                            return self._err(400, 'need msg')
                        data = run(thumb_bytes(peer, msg), timeout=90)
                    else:
                        data = run(chat_photo_bytes(peer), timeout=90)
                    if not data:
                        return self._err(404, 'no image')
                    with open(path, 'wb') as fh:
                        fh.write(data)
            except Exception as exc:
                _log_error(kind, exc)
                return self._err(502, '%s failed: %s: %s' % (kind, type(exc).__name__, exc))
            self.send_response(200)
            self.send_header('Content-Type', 'image/jpeg')
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'public, max-age=86400')
            self.send_header('Connection', 'close')
            self.close_connection = True
            self.end_headers()
            if self.command != 'HEAD':
                self.wfile.write(data)
            return
        if u.path == '/channel':
            peer = (q.get('peer') or [''])[0]
            page = _query_int(q, 'page', 1, 1, 100000)
            size = _query_int(q, 'size', 48, 1, 200)
            if not peer:
                return self._err(400, 'need peer')
            if not wait_ready(30):
                return self._err(503, 'MTProto 尚未连接')
            for attempt in range(2):
                try:
                    rows, has_more = run(channel_page(peer, page, size), timeout=_CHANNEL_REQUEST_TIMEOUT)
                    return self._json({'ok': True, 'videos': rows, 'has_more': bool(has_more)})
                except TimeoutError as exc:
                    _log_error('channel-timeout', exc)
                    return self._err(504, 'channel timed out; retry after metadata warmup')
                except Exception as exc:
                    _log_error('channel', exc)
                    if attempt == 0:
                        _entity_cache.pop(str(peer), None)
                        time.sleep(0.3)
                        continue
                    return self._err(502, 'channel failed: %s: %s' % (type(exc).__name__, exc))
        if u.path != '/stream':
            return self._err(404, 'not found')
        peer = (q.get('peer') or [''])[0]
        msg = (q.get('msg') or [''])[0]
        if not peer or not msg.isdigit():
            return self._err(400, 'need peer and msg')
        run(begin_stream(peer), timeout=2)
        stream_open = True

        def finish_stream():
            nonlocal stream_open
            if stream_open:
                run(end_stream(peer), timeout=2)
                stream_open = False

        try:
            try:
                obj, media, total, mime, name = run(media_info(peer, msg))
            except Exception as exc:
                return self._err(502, 'MTProto info failed: %s' % type(exc).__name__)
            if not obj or not total:
                return self._err(404, 'message has no video')
            rng = parse_range(self.headers.get('Range'), total)
            if rng is None:
                return self._err(416, 'invalid range')
            start, end, code = rng
            length = end - start + 1
            self.send_response(code)
            self.send_header('Content-Type', mime)
            self.send_header('Content-Length', str(length))
            self.send_header('Accept-Ranges', 'bytes')
            if code == 206:
                self.send_header('Content-Range', 'bytes %d-%d/%d' % (start, end, total))
            self.send_header('Connection', 'close')
            self.close_connection = True
            self.end_headers()
            if self.command == 'HEAD':
                return
            window = []
            pos = start
            remaining = length
            next_offset = start
            unscheduled = length
            try:
                window = run(open_range_window(media, next_offset, unscheduled), timeout=5)
                scheduled = sum(size for size, _ in window)
                next_offset += scheduled
                unscheduled -= scheduled
                while window:
                    expected, task = window[0]
                    try:
                        data = bytes(run(await_range_block(task)))
                    except Exception as exc:
                        _log_error('stream-block', IOError(
                            'peer=%s msg=%s offset=%d: %s: %s' %
                            (peer, msg, pos, type(exc).__name__, exc)))
                        self.close_connection = True
                        return
                    if len(data) != expected:
                        _log_error('stream-short-block', IOError(
                            'peer=%s msg=%s offset=%d expected=%d got=%d' %
                            (peer, msg, pos, expected, len(data))))
                        self.close_connection = True
                        return
                    try:
                        self.wfile.write(data)
                    except OSError:
                        self.close_connection = True
                        return
                    pos += expected
                    remaining -= expected
                    window.pop(0)
                    if unscheduled > 0:
                        next_size = min(_STREAM_BLOCK_SIZE, unscheduled)
                        next_window = run(
                            open_range_window(media, next_offset, next_size), timeout=5)
                        if not next_window:
                            raise IOError('range prefetch did not schedule the next block')
                        window.extend(next_window)
                        scheduled = sum(size for size, _ in next_window)
                        next_offset += scheduled
                        unscheduled -= scheduled
                if remaining != 0:
                    raise IOError('range stream ended with %d bytes remaining' % remaining)
            except Exception as exc:
                _log_error('stream-window', exc)
                self.close_connection = True
            finally:
                if window:
                    try:
                        run(close_range_window(window), timeout=10)
                    except Exception as exc:
                        _log_error('stream-close', exc)
        finally:
            finish_stream()

    do_HEAD = do_GET


def main():
    def worker():
        asyncio.set_event_loop(loop)

        async def connect_with_retry():
            while not ready.is_set():
                try:
                    await client.connect()
                    ready.set()
                except Exception as exc:
                    _log_error('connect', exc)
                    await asyncio.sleep(2)

        loop.run_until_complete(connect_with_retry())
        loop.run_forever()

    threading.Thread(target=worker, daemon=True).start()
    port = int(_cfg.get('port') or 8795)
    srv = ThreadingHTTPServer(('127.0.0.1', port), Handler)
    srv.daemon_threads = True
    print('tg-mtproto stream ready on %d' % port, flush=True)
    try:
        srv.serve_forever()
    finally:
        loop.call_soon_threadsafe(loop.stop)
        run(client.disconnect())
        srv.server_close()


if __name__ == '__main__':
    main()
