# -*- coding: utf-8 -*-
# 本文件只提供通用技术实现：造铲子，不评判用它挖什么。
# 不因名称、标题、描述等文字信息判定内容或用途；用途与判断权归使用者。
"""
Telegram 公开频道 Python 源 v2（WinBox）

独立实现：原有网页解析参考 tg.js；这不是加密 TG频道.hjs 的转换成果。
导入后进入「我的频道」→「粘贴链接，添加群组 / 频道」，
在本机浏览器打开的添加页粘贴链接即可。也可在本源搜索框粘贴链接添加。
无需填写 ext；可批量添加、去重、本地保存、改名、设标签、导入导出和移除。
在 Win-Box 内会自动读取已启用的本机代理；其他影视壳可用 TG_CHANNEL_PROXY 或添加页单独设置。

只读取 t.me/s/<username> 公开网页。消息/话题链接添加其所属频道；
邀请链接、私有消息、个人账号、机器人及无公开预览的群组无法这样读取。
频道列表遵循 CatVod 页码接口：首屏按需抓取，Win-Box 瀑布触底自动追加更早页面；
遇到文字页/重复页会有限跳过，缓存 10 分钟，可手动刷新和重试。
「最近视频」及关键词搜索覆盖每个频道最近 max_pages 页、最多 max_videos 条，
默认 2 页 / 120 条是这两项的读取配置。
浏览过的视频进入独立历史索引，搜索与标签分组覆盖索引；消息链接可直达单条公开消息。

数据保存在当前脚本旁 tg-channel-data/（channels.json / cache-v2.json / index-v2.json）；TG_CHANNEL_DATA_DIR 可指定数据目录。
用 Python 标准库，不要求登录 TG。未提供网页直链的大文件无法直接播放；
保留已有外部解析网关的可选接口，本文件不提供网关或登录会话。
原有 ext sources / channels / link、proxy、max_pages 等配置仍可使用。
"""

import asyncio
import base64
from contextlib import contextmanager
import http.cookiejar
import html as _html
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import threading
import webbrowser
import http.server
import time
import urllib.error
import urllib.parse
import urllib.request


TG_BASE = 'https://t.me'
TG_UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
         'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36')
TG_CACHE_TTL = 600
WATERFALL_CURSOR_TTL = 7 * 24 * 60 * 60
PAGE_SIZE = 48
PLACEHOLDER = ''
VERSION = '2.4.0'
_STATE_LOCK = threading.RLock()
_MANAGER_LOCK = threading.Lock()
MT_SERVICE_PORT = 8795
_MT_CONFIG = None
_MT_WARMUP_LOCK = threading.Lock()
_MT_SERVICE_START_LOCK = threading.Lock()
_MT_WARMUP_LAST_REQUEST = {}


def _mt_config_path(base=None):
    override = _s(os.environ.get('TG_MTCONFIG'))
    if override:
        return override
    base = base or _s(os.environ.get('TG_CHANNEL_DATA_DIR')) or os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.path.join(base, 'tg-channel-data', 'tg-mtproto-config.json'),
        os.path.join(base, 'tg-mtproto-config.json'),
    ]
    for path in candidates:
        if os.path.isfile(path):
            return path
    return candidates[0]


def _load_mt_config(base=None):
    """读取随包 Telethon 配置；没有配置时保持公开网页模式。"""
    global _MT_CONFIG
    if _MT_CONFIG is not None:
        return _MT_CONFIG
    obj = {}
    try:
        with open(_mt_config_path(base), 'r', encoding='utf-8-sig') as fh:
            value = json.load(fh)
        if isinstance(value, dict) and value.get('api_id') and value.get('api_hash') and value.get('session'):
            obj = value
    except Exception:
        pass
    _MT_CONFIG = obj
    return obj


def _mt_proxy_tuple(proxy):
    raw = _s(proxy)
    if not raw:
        return None
    if '://' not in raw:
        raw = 'socks5://' + raw
    parts = urllib.parse.urlsplit(raw)
    if not parts.hostname or not parts.port:
        return None
    return (parts.scheme, parts.hostname, parts.port)


def _mt_service_url():
    return 'http://127.0.0.1:%d' % int(_load_mt_config().get('port') or MT_SERVICE_PORT)


def _mt_service_running():
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(_mt_service_url() + '/health', timeout=1) as response:
            return response.read(8) == b'ok'
    except Exception:
        return False


def _mt_ensure_service():
    """按需启动随包 MTProto 流服务；已运行时直接复用。"""
    if _mt_service_running():
        return True
    # Automatic warming and a foreground click may arrive simultaneously.
    # Recheck after acquiring the lock so only one thread starts the session.
    with _MT_SERVICE_START_LOCK:
        if _mt_service_running():
            return True
        cfg = _load_mt_config()
        script = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'tg-stream-server.py')
        if not cfg or not os.path.isfile(script):
            return False
        flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0) | getattr(subprocess, 'DETACHED_PROCESS', 0)
        try:
            subprocess.Popen([sys.executable, script], cwd=os.path.dirname(script),
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, creationflags=flags, close_fds=True)
        except Exception:
            return False
        for _ in range(60):
            time.sleep(0.5)
            if _mt_service_running():
                return True
        return False


def _mt_http(path, params=None, timeout=30):
    if not _mt_ensure_service():
        raise RuntimeError('随包 MTProto 流服务未启动')
    url = _mt_service_url() + path
    if params:
        url += '?' + urllib.parse.urlencode(params)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    last_error = None
    last_body = ''
    for attempt in range(2):
        try:
            with opener.open(url, timeout=timeout) as response:
                return _json_value(response.read().decode('utf-8', 'replace'), {})
        except urllib.error.HTTPError as exc:
            try:
                body = exc.read().decode('utf-8', 'replace').strip()
            except Exception:
                body = ''
            if body:
                last_body = body
            detail = ': ' + last_body[:300] if last_body else ''
            last_error = RuntimeError('HTTP %d %s%s' % (exc.code, exc.reason, detail))
            if exc.code >= 500 and exc.code != 504 and attempt == 0:
                time.sleep(0.4)
                continue
            raise last_error
        except Exception:
            raise
    raise last_error


def _mt_start_warmup(force=False):
    """Request background metadata warming without delaying this PY call."""
    if not _load_mt_config():
        return False
    key = _mt_service_url()
    with _MT_WARMUP_LOCK:
        last_request = _MT_WARMUP_LAST_REQUEST.get(key, 0)
        if not force and time.monotonic() - last_request < 300:
            return False
        request_at = time.monotonic()
        _MT_WARMUP_LAST_REQUEST[key] = request_at

    def request():
        try:
            _mt_http('/warmup', timeout=5)
        except Exception:
            with _MT_WARMUP_LOCK:
                if _MT_WARMUP_LAST_REQUEST.get(key) == request_at:
                    _MT_WARMUP_LAST_REQUEST.pop(key, None)

    threading.Thread(target=request, name='tg-metadata-warmup', daemon=True).start()
    return True


def parse_tg_link(value, depth=0):
    """Recognise Telegram link families without requesting arbitrary URLs."""
    text = _html.unescape(str(value or '')).strip().strip('<>「」“”\"\'')
    bad = lambda kind, msg: {'kind': kind, 'error': msg}
    private = lambda: bad('private', '这是邀请/私有消息链接，公开网页无法读取。请提供该群组或频道的公开用户名链接。')
    if not text or depth > 2:
        return bad('invalid', '请输入 Telegram 群组或频道链接。')
    username = ''
    post = ''
    if re.fullmatch(r'@?[A-Za-z][A-Za-z0-9_]{3,31}', text):
        username = text.lstrip('@')
    elif re.fullmatch(r'tg:@?[A-Za-z][A-Za-z0-9_]{3,31}', text, re.I):
        username = text[3:].lstrip('@')
    else:
        if text.startswith('//'):
            text = 'https:' + text
        elif re.match(r'^(?:(?:www\.)?(?:t\.me|telegram\.me|telegram\.dog|telesco\.pe)/|[A-Za-z0-9_]+\.t\.me(?:/|$))', text, re.I):
            text = 'https://' + text
        try:
            u = urllib.parse.urlsplit(text)
            q = urllib.parse.parse_qs(u.query)
            if u.username or u.password or (u.port and u.port not in (80, 443)):
                return bad('invalid', '不是有效的 Telegram 公开链接。')
        except ValueError:
            return bad('invalid', '链接格式无效。')
        if u.scheme.lower() == 'tg':
            action = (u.netloc or u.path).strip('/').lower()
            if action in ('join', 'privatepost', 'openmessage'):
                return private()
            if action in ('resolve', 'boost'):
                username = (q.get('domain') or [''])[0]
                if not username and (q.get('phone') or q.get('channel')):
                    return private()
            elif action == 'msg_url' and q.get('url'):
                return parse_tg_link(q['url'][0], depth + 1)
            else:
                return bad('action', '这是 Telegram 功能链接，不是可添加的公开群组/频道。')
        elif u.scheme.lower() in ('http', 'https'):
            host = (u.hostname or '').lower()
            parts = [urllib.parse.unquote(x) for x in u.path.split('/') if x]
            if host.startswith('www.'):
                host = host[4:]
            if host.endswith('.t.me') and host.count('.') == 2:
                username = host[:-5]
            elif host in ('t.me', 'telegram.me', 'telegram.dog', 'telesco.pe'):
                if not parts:
                    return bad('invalid', '链接中没有频道用户名。')
                first = parts[0].lower()
                if first.startswith('+') or first in ('joinchat', 'c'):
                    return private()
                if first in ('iv', 'share') and q.get('url'):
                    return parse_tg_link(q['url'][0], depth + 1)
                if first in ('s', 'boost'):
                    parts = parts[1:]
                elif first in ('share', 'iv', 'addstickers', 'addemoji', 'addtheme', 'addlist',
                               'proxy', 'socks', 'login', 'confirmphone', 'setlanguage', 'bg',
                               'invoice', 'giftcode', 'contact', 'm', 'nft', 'a', 'k', 'auth') or first.startswith('$'):
                    return bad('action', '这是 Telegram 分享/邀请文件夹/贴纸/代理等功能链接，不是频道地址。')
                if not parts:
                    return bad('invalid', '链接中没有频道用户名。')
                username = parts[0]
                post = ''
                if len(parts) > 1:
                    if any(not x.isdigit() for x in parts[1:]):
                        return bad('action', '这是应用或功能链接；请粘贴群组/频道主页或消息链接。')
                    post = parts[-1]
            else:
                return bad('invalid', '不是 Telegram 链接（支持 t.me、telegram.me、telegram.dog、telesco.pe）。')
        else:
            return bad('invalid', '无法识别链接；可使用 https://t.me/频道名、@频道名 或 tg://resolve?domain=频道名。')
    if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{3,31}', username):
        return bad('invalid', '频道用户名格式无效。')
    username = username.lower()
    return {'kind': 'post' if post else 'public', 'username': username, 'post': post,
            'url': TG_BASE + '/' + username + ('/' + post if post else '')}


def _paste_links(text):
    """Extract links from a pasted paragraph; plain usernames only on their own line."""
    result = []
    for line in str(text or '').splitlines():
        line = line.strip()
        if not line:
            continue
        tokens = re.findall(r'(?i)(?:https?://|tg:(?://)?(?=resolve\?|join\?|privatepost\?|openmessage\?|boost\?|msg_url\?)|tg://|(?:www\.)?(?:t\.me|telegram\.me|telegram\.dog|telesco\.pe)/|[A-Za-z0-9_]+\.t\.me(?:/|\b))[^\s<>\"「」“”,;，；。]+|(?<![\w/])@[A-Za-z][A-Za-z0-9_]{3,31}\b|\btg:[A-Za-z][A-Za-z0-9_]{3,31}\b', line)
        result.extend(x.rstrip('.,;，。；!！?？)）]】\'') for x in tokens) if tokens else result.append(line)
    return list(dict.fromkeys(result))


def _s(value):
    return '' if value is None else str(value).strip()


def _html_decode(value):
    return _html.unescape(_s(value))


def _clean_text(value):
    text = _html_decode(value)
    text = re.sub(r'<br\s*/?>', '\n', text, flags=re.I)
    text = re.sub(r'</(?:p|div)>', '\n', text, flags=re.I)
    text = re.sub(r'<script[\s\S]*?</script>', '', text, flags=re.I)
    text = re.sub(r'<style[\s\S]*?</style>', '', text, flags=re.I)
    text = re.sub(r'<[^>]+>', '', text)
    text = text.replace('\xa0', ' ')
    text = re.sub(r'[ \t]+\n', '\n', text)
    text = re.sub(r'\n{3,}', '\n\n', text)
    text = re.sub(r'[ \t]{2,}', ' ', text)
    return text.strip()


def _attr(text, name):
    m = re.search(r'(?:^|\s)%s\s*=\s*(["\'])(.*?)\1' % re.escape(name),
                  _s(text), flags=re.I | re.S)
    return m.group(2) if m else ''


def _first(text, pattern, group=1):
    m = re.search(pattern, _s(text), flags=re.I | re.S)
    try:
        return m.group(group) if m else ''
    except IndexError:
        return ''


def _css_url(style):
    return _html_decode(_first(style, r'url\((?:["\']?)([^"\')]+)'))


def _abs_url(value, base=TG_BASE):
    value = _s(value)
    if not value:
        return ''
    if value.startswith('//'):
        return 'https:' + value
    if re.match(r'^https?://', value, re.I):
        return value
    return urllib.parse.urljoin(base or TG_BASE, value)


def _split_tags(value):
    if isinstance(value, (list, tuple)):
        value = ','.join(_s(x) for x in value)
    out, seen = [], set()
    for item in re.split(r'[,\n\r，、#]+', _s(value)):
        item = item.strip()
        key = item.lower()
        if item and key not in seen:
            seen.add(key)
            out.append(item)
    return out


def _extract_tags(text):
    out, seen = [], set()
    pattern = r'(^|[\s([{"\'“‘，。！？、：；])#([^\s#.,;:!?()[\]{}<>"\'“”‘’，。！？、：；]+)'
    for m in re.finditer(pattern, _s(text), flags=re.I):
        tag = m.group(2).strip('#').strip()
        if tag and tag.lower() not in seen:
            seen.add(tag.lower())
            out.append(tag)
    return out


def _split_source_lines(value):
    text = _s(value)
    if not text:
        return []
    return [x.strip() for x in re.split(r'[\n\r]+|,\s*(?=https?://|@?[A-Za-z0-9_]{4,})', text)
            if x.strip()]


def _json_value(value, default=None):
    if isinstance(value, (dict, list)):
        return value
    text = _s(value)
    if not text:
        return default
    try:
        return json.loads(text)
    except Exception:
        return default


def _bool(value, default=False):
    if value is None or value == '':
        return default
    if isinstance(value, bool):
        return value
    return _s(value).lower() not in ('0', 'false', 'no', 'off', '否')


def _int(value, default, low=None, high=None):
    try:
        value = int(value)
    except Exception:
        value = default
    if low is not None:
        value = max(low, value)
    if high is not None:
        value = min(high, value)
    return value


def _pack(value):
    raw = json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    return base64.urlsafe_b64encode(raw).decode('ascii').rstrip('=')


def _unpack(value):
    try:
        raw = base64.urlsafe_b64decode(_s(value) + '=' * (-len(_s(value)) % 4))
        obj = json.loads(raw.decode('utf-8'))
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def _duration_seconds(value):
    text = _s(value)
    if not text:
        return 0
    try:
        parts = [int(x) for x in text.split(':')]
        if len(parts) == 3:
            return parts[0] * 3600 + parts[1] * 60 + parts[2]
        if len(parts) == 2:
            return parts[0] * 60 + parts[1]
        return parts[0]
    except Exception:
        return 0


def _duration_text(seconds):
    value = _int(seconds, 0, 0)
    if value <= 0:
        return ''
    hours, rest = divmod(int(value), 3600)
    minutes, secs = divmod(rest, 60)
    return ('%d:%02d:%02d' % (hours, minutes, secs)) if hours else ('%02d:%02d' % (minutes, secs))


def _slug(value):
    text = re.sub(r'[^A-Za-z0-9_-]+', '-', _s(value)).strip('-_').lower()
    return text or 'source'


def _proxy_url(value):
    proxy = _s(value)
    if not proxy:
        return ''
    try:
        u = urllib.parse.urlsplit(proxy)
        if u.scheme.lower() not in ('http', 'https') or not u.hostname:
            return ''
        if u.path not in ('', '/') or u.query or u.fragment:
            return ''
        u.port
        return proxy
    except Exception:
        return ''


def _expiring_token(url):
    try:
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(_s(url)).query)
    except Exception:
        return False
    return any(key in query for key in ('token', 'expires', 'expire', 'st', 'e'))


def _auto_proxy():
    """Read an opt-in proxy without assuming any channel name or content purpose."""
    from_env = _proxy_url(os.environ.get('TG_CHANNEL_PROXY'))
    if from_env:
        return from_env
    here = os.path.dirname(os.path.abspath(__file__))
    for _ in range(6):
        candidate = os.path.join(here, 'data', 'proxy.json')
        if os.path.isfile(candidate):
            try:
                with open(candidate, 'r', encoding='utf-8-sig') as fh:
                    obj = json.load(fh)
                settings = obj.get('settings') if isinstance(obj, dict) else None
                if isinstance(settings, str):
                    settings = _json_value(settings, {})
                if not isinstance(settings, dict):
                    settings = obj
                if isinstance(settings, dict) and _bool(settings.get('enabled'), False):
                    return _proxy_url(settings.get('url') or settings.get('proxy'))
            except Exception:
                pass
        parent = os.path.dirname(here)
        if parent == here:
            break
        here = parent
    return ''


def _page(items, page):
    page = _int(page, 1, 1)
    total = len(items)
    start = (page - 1) * PAGE_SIZE
    return {
        'page': page,
        'pagecount': max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE),
        'limit': PAGE_SIZE,
        'total': total,
        'list': items[start:start + PAGE_SIZE],
    }


class Spider(object):
    def __init__(self):
        self.ext = {}
        self.sources = []
        self.max_pages = 2
        self.max_videos = 120
        self.include_untagged = True
        self.resolver_url = ''
        self.resolver_token = ''
        self.resolver_listing = False
        self.proxy = ''
        self.timeout = 18
        self._opener = None
        self._cache = {}
        self._configured = []
        self._errors = []
        self._manager = None
        base = os.environ.get('TG_CHANNEL_DATA_DIR') or os.path.join(os.path.dirname(os.path.abspath(__file__)), 'tg-channel-data')
        self._state_path = os.path.join(base, 'channels.json')
        self._account_path = os.path.join(base, 'account-channels.json')
        self._cache_path = os.path.join(base, 'cache-v2.json')
        self._index_path = os.path.join(base, 'index-v2.json')
        self._cache = {}
        self._index = {}
        self._load_cache()
        self._load_index()

    # -------------------------------------------------------------- 配置/缓存
    def init(self, ext=''):
        obj = _json_value(ext, {}) if isinstance(ext, str) else (ext or {})
        if not isinstance(obj, dict):
            obj = {}
        params = obj.get('params') or obj.get('config') or obj.get('settings') or obj.get('parameters') or {}
        if isinstance(params, str):
            params = _json_value(params, {}) or {}
        if not isinstance(params, dict):
            params = {}
        merged = dict(obj)
        merged.update(params)
        self.ext = merged
        raw_sources = merged.get('sources') or merged.get('channels') or merged.get('频道') or []
        rows = _json_value(raw_sources, raw_sources)
        if isinstance(rows, dict):
            rows = [rows]
        if isinstance(rows, str):
            rows = [{'url': x} for x in _split_source_lines(rows)]
        if not isinstance(rows, list):
            rows = []
        rows = list(rows)
        link = merged.get('link') or merged.get('url')
        if link:
            rows.extend({'url': x} for x in _split_source_lines(link))
        self._configured = self._normalize_sources(list(rows))
        self.max_pages = _int(merged.get('max_pages', merged.get('maxPages')), 2, 1, 8)
        self.max_videos = _int(merged.get('max_videos', merged.get('maxVideos')), 120, 10, 500)
        self.include_untagged = _bool(merged.get('include_untagged', merged.get('includeUntagged')), True)
        self.resolver_url = _s(merged.get('mtproto_resolver_url') or merged.get('mtprotoResolverURL'))
        if not re.match(r'^https?://', self.resolver_url, re.I):
            self.resolver_url = ''
        self.resolver_token = _s(merged.get('mtproto_resolver_token') or merged.get('mtprotoResolverToken'))
        self.resolver_listing = _bool(merged.get('mtproto_resolver_listing', merged.get('mtprotoResolverListing')), False)
        # 随包 Telethon：配置文件存在即启用账号内频道/群组读取，可用 ext 显式关闭。
        self.mt_config = _load_mt_config() if _bool(merged.get('mtproto_direct'), True) else {}
        self.mt_direct = bool(self.mt_config)
        self.proxy = _s(merged.get('proxy'))
        self.timeout = _int(merged.get('timeout'), 18, 5, 60)
        self._opener = None
        self._refresh_sources()
        if self.mt_direct and self._read_account_state():
            _mt_start_warmup()

    def _read_state(self):
        try:
            with open(self._state_path, 'r', encoding='utf-8-sig') as fh:
                state = json.load(fh)
        except FileNotFoundError:
            return {'channels': [], 'proxy': ''}
        if not isinstance(state, dict) or not isinstance(state.get('channels'), list):
            raise ValueError('频道记录格式错误，请保留 channels.json 排查；未覆盖原记录。')
        return state

    @staticmethod
    def _atomic_json(path, data):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix='.tg-', suffix='.tmp', dir=os.path.dirname(path))
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as fh:
                json.dump(data, fh, ensure_ascii=False, indent=2)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def _refresh_sources(self):
        with _STATE_LOCK:
            state = self._read_state()
            seen = set()
            self.sources = []
            for source in self._configured + self._normalize_sources(state['channels']) + self._account_sources():
                if source['id'] not in seen:
                    seen.add(source['id'])
                    self.sources.append(source)
            proxy = _s(self.ext.get('proxy') or state.get('proxy')) or _auto_proxy()
            if proxy != self.proxy:
                self.proxy, self._opener = proxy, None

    @contextmanager
    def _state_write_lock(self):
        # WinBox can run several Python workers for one source.
        with _STATE_LOCK:
            os.makedirs(os.path.dirname(self._state_path), exist_ok=True)
            with open(self._state_path + '.lock', 'a+b') as fh:
                if fh.seek(0, 2) == 0:
                    fh.write(b'\0')
                    fh.flush()
                if os.name == 'nt':
                    import msvcrt
                    def acquire():
                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    def release():
                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    def acquire():
                        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    def release():
                        fcntl.flock(fh, fcntl.LOCK_UN)
                deadline = time.monotonic() + 5
                while True:
                    try:
                        acquire()
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise RuntimeError('频道列表正在由另一个窗口保存，请稍后重试。')
                        time.sleep(0.05)
                try:
                    yield
                finally:
                    release()

    def _add_links(self, text):
        links = _paste_links(text)
        if len(links) > 100:
            raise ValueError('单次最多添加 100 个链接，请分批粘贴。')
        if not links:
            return [{'ok': False, 'message': '请先粘贴链接。'}]
        results = []
        with self._state_write_lock():
            state = self._read_state()
            existing = {x.get('username') for x in self._configured}
            existing.update(x.get('username') for x in self._normalize_sources(state['channels']))
            pending = []
            for link in links:
                parsed = parse_tg_link(link)
                name = parsed.get('username')
                if not name:
                    results.append({'ok': False, 'input': link, 'kind': parsed['kind'], 'message': parsed['error']})
                    continue
                duplicate = name in existing
                if not duplicate:
                    pending.append({'url': TG_BASE + '/' + parsed['username']})
                    existing.add(name)
                results.append({'ok': True, 'username': name, 'added': not duplicate,
                                'message': ('已在列表：@' if duplicate else '已添加：@') + name})
            if pending:
                state['channels'] = state['channels'] + pending
                self._atomic_json(self._state_path, state)
            self._refresh_sources()
        return results

    def _remove_channel(self, name):
        parsed = parse_tg_link(name)
        if not parsed.get('username'):
            raise ValueError('频道名无效。')
        name = parsed['username']
        with self._state_write_lock():
            if any(x.get('username') == name for x in self._configured):
                raise ValueError('这是 ext 配置中的频道，请在源配置中移除；本地添加的频道可在这里删除。')
            state = self._read_state()
            state['channels'] = [x for x in state['channels']
                                 if parse_tg_link(x.get('url') if isinstance(x, dict) else x).get('username') != name]
            self._atomic_json(self._state_path, state)
            self._refresh_sources()

    def _update_channel(self, name, title='', tags=None):
        parsed = parse_tg_link(name)
        username = parsed.get('username')
        if not username:
            raise ValueError('频道名无效。')
        if any(x.get('username') == username for x in self._configured):
            raise ValueError('这是 ext 配置中的频道，请在源配置中修改；本机添加的频道可在这里编辑。')
        if isinstance(tags, str):
            tags = _split_tags(tags)
        elif isinstance(tags, (list, tuple)):
            tags = [x for x in (_s(v).strip() for v in tags) if x]
        else:
            tags = []
        title = _s(title).strip()[:60]
        with self._state_write_lock():
            state = self._read_state()
            found = False
            for index, row in enumerate(state['channels']):
                value = row.get('url') if isinstance(row, dict) else row
                if parse_tg_link(value).get('username') != username:
                    continue
                if not isinstance(row, dict):
                    row = {'url': value}
                    state['channels'][index] = row
                if title:
                    row['name'] = title
                else:
                    row.pop('name', None)
                row['tags'] = tags
                found = True
            if not found:
                raise ValueError('本机频道不存在，请先在添加页添加。')
            self._atomic_json(self._state_path, state)
            self._refresh_sources()
            source = self._source_by_id(username)
            self._sync_index_source_locked(username, source.get('title') if source else title, tags)

    def _export_channels(self):
        with self._state_write_lock():
            rows = list(self._read_state()['channels'])
        configured = {row.get('username') for row in self._configured}
        exported, seen = [], set()
        for row in rows:
            value = row.get('url') or row.get('link') if isinstance(row, dict) else row
            parsed = parse_tg_link(value)
            username = _s(parsed.get('username'))
            if not username or username in configured or username in seen:
                continue
            seen.add(username)
            item = {'url': TG_BASE + '/' + username,
                    'tags': _split_tags(row.get('tags')) if isinstance(row, dict) else []}
            name = _s(row.get('name') or row.get('title')) if isinstance(row, dict) else ''
            if name:
                item['name'] = name[:60]
            exported.append(item)
        return {'version': 1, 'channels': exported}

    def _import_channels(self, payload):
        if isinstance(payload, list):
            rows = payload
        elif isinstance(payload, dict):
            if payload.get('version') not in (None, 1):
                raise ValueError('不支持的频道备份版本。')
            rows = payload.get('channels')
        else:
            rows = None
        if not isinstance(rows, list):
            raise ValueError('导入文件必须包含 channels 列表。')
        if len(rows) > 100:
            raise ValueError('单次最多导入 100 个频道，请分批导入。')

        prepared, seen = [], set()
        for index, row in enumerate(rows, 1):
            if isinstance(row, dict):
                value = row.get('url') or row.get('link') or row.get('username')
                has_name = 'name' in row or 'title' in row
                name = _s(row.get('name') or row.get('title')).strip()[:60]
                has_tags = 'tags' in row
                tags = _split_tags(row.get('tags')) if has_tags else []
            elif isinstance(row, str):
                value, has_name, name, has_tags, tags = row, False, '', False, []
            else:
                raise ValueError('第 %d 条不是有效频道记录。' % index)
            parsed = parse_tg_link(value)
            username = _s(parsed.get('username'))
            if not username:
                raise ValueError('第 %d 条链接无效：%s' % (index, parsed.get('error') or '不是公开频道链接'))
            if username in seen:
                raise ValueError('导入文件中重复包含 @%s。' % username)
            seen.add(username)
            prepared.append({'username': username, 'url': TG_BASE + '/' + username,
                             'has_name': has_name, 'name': name,
                             'has_tags': has_tags, 'tags': tags})

        result = {'added': 0, 'updated': 0, 'skipped': 0}
        changed_users = []
        with self._state_write_lock():
            state = self._read_state()
            local_indexes = {}
            for index, row in enumerate(state['channels']):
                value = row.get('url') or row.get('link') if isinstance(row, dict) else row
                username = _s(parse_tg_link(value).get('username'))
                if username and username not in local_indexes:
                    local_indexes[username] = index

            for item in prepared:
                username = item['username']
                if any(source.get('username') == username for source in self._configured):
                    result['skipped'] += 1
                    continue
                index = local_indexes.get(username)
                if index is None:
                    record = {'url': item['url'], 'tags': item['tags'] if item['has_tags'] else []}
                    if item['has_name'] and item['name']:
                        record['name'] = item['name']
                    state['channels'].append(record)
                    local_indexes[username] = len(state['channels']) - 1
                    result['added'] += 1
                    changed_users.append(username)
                    continue

                old = state['channels'][index]
                record = dict(old) if isinstance(old, dict) else {'url': old}
                record['url'] = item['url']
                if item['has_name']:
                    if item['name']:
                        record['name'] = item['name']
                    else:
                        record.pop('name', None)
                if item['has_tags']:
                    record['tags'] = item['tags']
                if record != old:
                    state['channels'][index] = record
                    result['updated'] += 1
                    changed_users.append(username)
                else:
                    result['skipped'] += 1

            if changed_users:
                self._atomic_json(self._state_path, state)
                self._refresh_sources()
                for username in changed_users:
                    source = self._source_by_id(username)
                    if source:
                        self._sync_index_source_locked(username, source.get('title'), source.get('default_tags') or [])
        return result

    def _save_proxy(self, proxy):
        proxy = _s(proxy)
        if proxy:
            p = urllib.parse.urlsplit(proxy)
            if p.scheme not in ('http', 'https') or not p.hostname or p.path not in ('', '/') or p.query or p.fragment:
                raise ValueError('请填写 HTTP 代理地址，例如 http://127.0.0.1:7890；端口以你的代理软件为准。')
            try:
                p.port
            except ValueError:
                raise ValueError('代理端口无效。')
        with self._state_write_lock():
            state = self._read_state()
            state['proxy'] = proxy
            self._atomic_json(self._state_path, state)
            self._refresh_sources()

    @staticmethod
    def _info(title, text='', folder=False, vid=''):
        return {'vod_id': vid or ('info.' + _pack({'title': title, 'text': text})),
                'vod_name': title, 'vod_pic': '', 'vod_remarks': text.split('\n')[0][:80],
                'vod_content': text, 'vod_tag': 'folder' if folder else ''}

    def _channel_display_sources(self):
        """返回「我的频道」的展示身份：账号 backend 优先，并按 username 去重。

        channels.json 与 account-channels.json 是两个独立的状态文件；这里只做展示层
        的身份合并，不猜测、不改写任一状态。账号状态有同 username 时，使用 MTProto
        peer 作为唯一打开身份，删除账号项后公开状态仍会自然恢复显示。
        """
        self._refresh_sources()
        account_usernames = {
            _s(source.get('username')).lower()
            for source in self.sources
            if source.get('backend') == 'mt' and _s(source.get('username'))
        }
        displayed = []
        for source in self.sources:
            username = _s(source.get('username')).lower()
            if source.get('backend') != 'mt' and username in account_usernames:
                continue
            displayed.append(source)
        return displayed

    def _channel_items(self, manage=False):
        sources = self._channel_display_sources()
        items = [self._info('➕ 粘贴链接，添加群组 / 频道', '打开添加页，支持一次粘贴多个链接', True, 'tg.add.ui')]
        configured_ids = {source['id'] for source in self._configured}
        for source in sources:
            sid = source['id']
            if source.get('backend') == 'mt':
                peer = _s(source.get('peer'))
                card_id = 'mtproto:' + _pack({'peer': peer, 'title': source.get('title', '')})
                items.append(self._info(source['title'], '通过账号权限读取，支持封面和翻页。', True, card_id))
                if manage:
                    items.append(self._info('移除 ' + source['title'], '点击移除账号频道列表中的这一项', True,
                                            'mtproto.remove.' + peer))
                continue
            items.append(self._info(source['title'], source.get('public_url') or source.get('error', ''), True,
                                    'source:' + sid + ':all'))
            if manage and sid not in configured_ids:
                items.append(self._info('移除 ' + source['title'], '点击移除本机保存的频道', True, 'tg.remove.' + sid))
        if not sources:
            items.append(self._info('还没有添加频道', '点上面的添加入口；也可以在本源搜索框粘贴频道链接并搜索。'))
        return items

    def _open_manager(self):
        with _MANAGER_LOCK:
            if self._manager is None or not self._manager['thread'].is_alive():
                token = secrets.token_urlsafe(24)
                server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), _manager_handler(self, token))
                server.daemon_threads = True
                server.timeout = 1
                server.idle_until = time.monotonic() + 900
                def run():
                    try:
                        while time.monotonic() < server.idle_until:
                            server.handle_request()
                    finally:
                        server.server_close()
                thread = threading.Thread(target=run, daemon=True)
                self._manager = {'server': server, 'thread': thread,
                                 'url': 'http://127.0.0.1:%d/%s/' % (server.server_port, token)}
                thread.start()
            self._manager['server'].idle_until = time.monotonic() + 900
            url = self._manager['url']
        webbrowser.open(url, new=1)
        return url

    def _read_cache_file(self):
        try:
            with open(self._cache_path, 'r', encoding='utf-8-sig') as fh:
                obj = json.load(fh)
            return obj if isinstance(obj, dict) else {}
        except Exception:
            return {}

    def _load_cache(self):
        self._cache = self._read_cache_file()

    def _write_cache(self, updates=None, delete_prefixes=()):
        updates = updates or {}
        try:
            with self._state_write_lock():
                current = self._read_cache_file()
                for key in list(current):
                    if any(key.startswith(prefix) for prefix in delete_prefixes):
                        current.pop(key, None)
                current.update(updates)
                self._atomic_json(self._cache_path, current)
                self._cache = current
        except Exception:
            self._cache.update(updates)

    def _cache_set(self, key, entry, delete_prefixes=()):
        self._write_cache({key: entry}, delete_prefixes)

    def _read_index_file(self):
        try:
            with open(self._index_path, 'r', encoding='utf-8-sig') as fh:
                obj = json.load(fh)
            videos = obj.get('videos') if isinstance(obj, dict) else None
            return videos if isinstance(videos, dict) else {}
        except Exception:
            return {}

    def _load_index(self):
        self._index = self._read_index_file()

    def _save_index_unlocked(self):
        try:
            self._atomic_json(self._index_path, {'videos': self._index})
        except Exception:
            pass

    def _index_videos(self, videos):
        with self._state_write_lock():
            current = self._read_index_file()
            changed = False
            for video in videos or []:
                vid = _s(video.get('id')) if isinstance(video, dict) else ''
                if not vid:
                    continue
                current[vid] = video
                changed = True
            if not changed:
                return
            limit = 5000
            if len(current) > limit:
                order = sorted(current, key=lambda k: _int(current[k].get('cached_at'), 0))
                for key in order[:len(current) - limit]:
                    current.pop(key, None)
            self._index = current
            self._save_index_unlocked()

    def _sync_index_source_locked(self, sid, title=None, tags=None):
        current = self._read_index_file()
        changed = False
        for video in current.values():
            if not isinstance(video, dict) or video.get('source_id') != sid:
                continue
            if title is not None:
                video['source_title'] = title
            if tags is not None:
                video['tags'] = list(tags)
            changed = True
        if changed:
            self._index = current
            self._save_index_unlocked()

    def _indexed_videos(self, scope='all'):
        self._refresh_sources()
        allowed = {x['id'] for x in self.sources}
        with self._state_write_lock():
            self._index = self._read_index_file()
            items = list(self._index.values())
        rows = []
        for video in items:
            if not isinstance(video, dict) or video.get('source_id') not in allowed:
                continue
            if scope != 'all' and video.get('source_id') != scope:
                continue
            rows.append(video)
        return self._sort(self._unique(rows))

    @staticmethod
    def _parse_link(value):
        return parse_tg_link(value)

    def _normalize_sources(self, rows):
        out, seen = [], set()
        for index, row in enumerate(rows):
            if isinstance(row, dict):
                value = row.get('url') or row.get('link') or row.get('href') or row.get('value')
                name = _s(row.get('name') or row.get('title'))
                tags = _split_tags(row.get('tags'))
            else:
                value, name, tags = row, '', []
            parsed = self._parse_link(value)
            username = _s(parsed.get('username'))
            key = username.lower() if username else _s(value).lower()
            if key in seen:
                continue
            seen.add(key)
            sid = _slug(username or name or value or ('source-%d' % (index + 1)))
            source = {
                'id': sid,
                'username': username,
                'title': name or (('@' + username) if username else 'Telegram 链接'),
                'custom_title': bool(name),
                'url': _s(value),
                'default_tags': tags,
                'web_url': TG_BASE + '/s/' + username if username else '',
                'public_url': TG_BASE + '/' + username if username else '',
                'unsupported': not bool(username),
                'error': parsed.get('error', ''),
            }
            out.append(source)
        return out

    # -------------------------------------------------------------- 网络
    def _build_opener(self):
        handlers = []
        if self.proxy:
            handlers.append(urllib.request.ProxyHandler({'http': self.proxy, 'https': self.proxy}))
        else:
            handlers.append(urllib.request.ProxyHandler())
        handlers.append(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        self._opener = urllib.request.build_opener(*handlers)

    def _fetch(self, url):
        if self._opener is None:
            self._build_opener()
        req = urllib.request.Request(url, headers={
            'User-Agent': TG_UA,
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
            'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.7',
            'Referer': TG_BASE + '/',
        })
        for attempt in range(2):
            try:
                with self._opener.open(req, timeout=self.timeout) as response:
                    return response.getcode(), response.geturl(), response.read()
            except urllib.error.HTTPError as exc:
                return exc.code, exc.geturl(), exc.read() or b''
            except Exception:
                if attempt:
                    raise
                time.sleep(0.25)
        return 0, url, b''

    def _post_json(self, url, payload):
        if self._opener is None:
            self._build_opener()
        headers = {'User-Agent': TG_UA, 'Accept': 'application/json', 'Content-Type': 'application/json'}
        if self.resolver_token:
            headers['Authorization'] = 'Bearer ' + self.resolver_token
        body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        req = urllib.request.Request(url, data=body, headers=headers, method='POST')
        with self._opener.open(req, timeout=max(self.timeout, 30)) as response:
            raw = response.read().decode('utf-8', 'replace')
        obj = _json_value(raw, {})
        if not isinstance(obj, dict):
            return {}
        if obj.get('ok') is False:
            raise RuntimeError(_s(obj.get('error') or obj.get('message')) or '解析网关返回失败')
        for key in ('result', 'playback', 'data'):
            if isinstance(obj.get(key), dict):
                obj = obj[key]
        return obj

    # -------------------------------------------------------------- Telegram HTML
    @staticmethod
    def _message_count(text):
        return len(re.findall(r'<div\b[^>]*class=["\'][^"\']*\btgme_widget_message_wrap\b[^"\']*["\'][^>]*>', _s(text), re.I))

    @staticmethod
    def _message_blocks(text):
        raw = _s(text)
        starts = [m.start() for m in re.finditer(r'<div\b[^>]*class=["\'][^"\']*\btgme_widget_message_wrap\b[^"\']*["\'][^>]*>', raw, re.I)]
        if not starts:
            # Single-message embed pages (t.me/<user>/<id>?embed=1) omit the
            # tgme_widget_message_wrap wrapper and expose one data-post message div.
            starts = [m.start() for m in re.finditer(
                r'<div\b[^>]*class=["\'][^"\']*\btgme_widget_message\b[^"\']*["\'][^>]*\bdata-post\s*=',
                raw, re.I)]
        parts = [raw[start:(starts[i + 1] if i + 1 < len(starts) else len(raw))] for i, start in enumerate(starts)]
        return [x for x in parts if 'js-message_video_player' in x]

    @staticmethod
    def _preview_unavailable_reason(text, source):
        username = _s(source.get('username') if isinstance(source, dict) else source)
        label = _clean_text(_first(
            text,
            r'<div\b[^>]*class=["\'][^"\']*\btgme_page_extra\b[^"\']*["\'][^>]*>([\s\S]*?)</div>'))
        lower = label.lower()
        if 'member' in lower or '成员' in label:
            hint = ('这是公开群组 @%s（%s），Telegram 未向 /s/ 网页开放群组历史消息，无法列出全部视频；'
                    '可粘贴具体消息链接（https://t.me/%s/<消息号>）单独查看。' % (username, label, username))
            return hint
        if 'subscriber' in lower or '订阅' in label:
            return ('公开频道 @%s（%s）没有开放网页预览（可能受登录或内容限制），无法通过 t.me/s 读取消息列表。'
                    % (username, label))
        return ('该地址没有公开消息预览，可能是个人/机器人、私有群组或关闭了公开历史；'
                '公开用户名不代表一定有网页视频。')

    @staticmethod
    def _players(block):
        out = []
        pattern = re.compile(r'<a\b([^>]*class=["\'][^"\']*js-message_video_player[^"\']*["\'][^>]*)>([\s\S]*?)(?=</a>)', re.I)
        for match in pattern.finditer(block):
            out.append({'open': match.group(1) or '', 'html': '<a ' + (match.group(1) or '') + '>' + (match.group(2) or '') + '</a>'})
        return out

    @staticmethod
    def _next_url(text, source):
        for tag in re.findall(r'<(?:a|link)\b[^>]*>', text, re.I):
            if 'tme_messages_more' not in _attr(tag, 'class') and _attr(tag, 'rel') != 'prev':
                continue
            before = _attr(tag, 'data-before')
            if not before:
                target = urllib.parse.urlsplit(_abs_url(_html_decode(_attr(tag, 'href')), source['web_url']))
                expected = urllib.parse.urlsplit(source['web_url'])
                if target.hostname != expected.hostname or target.path != expected.path:
                    continue
                before = (urllib.parse.parse_qs(target.query).get('before') or [''])[0]
            if before.isdigit() and int(before) > 0:
                return source['web_url'] + '?before=' + before
        return ''

    @staticmethod
    def _page_title(text):
        title = next((_attr(t, 'content') for t in re.findall(r'<meta\b[^>]*>', text, re.I)
                      if _attr(t, 'property') == 'og:title'), '') or _first(text, r'<title>([\s\S]*?)</title>')
        return re.sub(r'\s+[-–]\s+Telegram\s*$', '', _html_decode(title), flags=re.I).strip()

    @staticmethod
    def _images(block, class_pattern):
        out = []
        for tag in re.findall(r'<(?:i|div)\b[^>]*>', block, flags=re.I):
            if re.search(class_pattern, _attr(tag, 'class'), re.I):
                image = _abs_url(_css_url(_attr(tag, 'style')), TG_BASE)
                if image and image not in out:
                    out.append(image)
        return out

    @staticmethod
    def _aspect(player):
        ratio = _s(_attr(player.get('open', ''), 'data-ratio'))
        try:
            ratio = float(ratio)
        except Exception:
            ratio = 0
        if ratio > 0:
            if ratio < 0.72:
                return '9:16'
            if ratio < 1.18:
                return '1:1'
            if ratio < 1.55:
                return '4:3'
            return '16:9'
        style = _attr(_first(player.get('html', ''), r'<div\b[^>]*class=["\'][^"\']*tgme_widget_message_video_wrap[^"\']*["\'][^>]*>', group=0), 'style')
        width = _first(style, r'width\s*:\s*([0-9.]+)px')
        padding = _first(style, r'padding-top\s*:\s*([0-9.]+)%')
        try:
            if float(width) > 0 and float(padding) > 0:
                ratio = 100 / float(padding)
                if ratio < 0.86:
                    return '9:16'
                if ratio < 1.18:
                    return '1:1'
                if ratio < 1.55:
                    return '4:3'
        except Exception:
            pass
        return '16:9'

    @staticmethod
    def _post_path(url):
        m = re.match(r'^https?://(?:www\.)?t\.me/([^/?#]+/\d+)', _s(url), re.I)
        return m.group(1) if m else ''

    @staticmethod
    def _title(overview, source_title, number, index):
        first = next((x.strip() for x in _s(overview).splitlines()
                      if x.strip() and not re.match(r'^#[^\s]+(?:\s+#[^\s]+)*$', x.strip())), '')
        title = first or ('%s #%s' % (source_title, number))
        if index > 0:
            title += ' · %d' % (index + 1)
        return title[:64]

    @staticmethod
    def _unsupported(player_html):
        label = _clean_text(_first(player_html, r'<div\b[^>]*class=["\'][^"\']*message_media_not_supported_label[^"\']*["\'][^>]*>([\s\S]*?)</div>'))
        if 'too big' in label.lower():
            return 'Telegram 公开网页未提供大文件直链，可配置 MTProto 解析网关。'
        return label or 'Telegram 公开网页没有提供可直接播放的视频地址。'

    def _parse_videos(self, text, source):
        videos = []
        for block in self._message_blocks(text):
            block_post = _html_decode(_attr(block, 'data-post'))
            text_html = _first(block, r'<div\b[^>]*class=["\'][^"\']*tgme_widget_message_text[^"\']*["\'][^>]*>([\s\S]*?)</div>')
            overview = _clean_text(text_html)
            tags = _extract_tags(overview) + [x for x in source.get('default_tags', []) if x not in _extract_tags(overview)]
            if not tags and self.include_untagged:
                tags = ['未打标签']
            if not tags:
                continue
            thumbs = self._images(block, r'tgme_widget_message_video_thumb')
            durations = [_clean_text(x) for x in re.findall(r'<time\b[^>]*class=["\'][^"\']*message_video_duration[^"\']*["\'][^>]*>([\s\S]*?)</time>', block, flags=re.I)]
            date_iso = _html_decode(_first(block, r'<time\b[^>]*datetime=["\']([^"\']+)'))
            date_text = _clean_text(_first(block, r'<a\b[^>]*class=["\'][^"\']*tgme_widget_message_date[^"\']*["\'][\s\S]*?<time\b[^>]*>([\s\S]*?)</time>'))
            views = _clean_text(_first(block, r'<span\b[^>]*class=["\'][^"\']*tgme_widget_message_views[^"\']*["\'][^>]*>([\s\S]*?)</span>'))
            for index, player in enumerate(self._players(block)):
                phtml = player['html']
                # Read only media elements: an image's src must never become a video URL.
                src = next((_abs_url(_html_decode(_attr(tag, 'src')), TG_BASE)
                            for tag in re.findall(r'<(?:video|source)\b[^>]*>', phtml, re.I)
                            if _attr(tag, 'src')), '')
                href = _abs_url(_html_decode(_attr(player['open'], 'href')), TG_BASE)
                if not re.match(r'^https?://(?:www\.)?t\.me/', href, re.I):
                    href = ''
                post_path = self._post_path(href) or block_post
                if not post_path:
                    continue
                number = post_path.rsplit('/', 1)[-1]
                duration = (_clean_text(_first(phtml, r'<time\b[^>]*class=["\'][^"\']*message_video_duration[^"\']*["\'][^>]*>([\s\S]*?)</time>'))
                            or (durations[index] if index < len(durations) else '')
                            or (durations[0] if durations else ''))
                playable = bool(re.match(r'^https?://', src, re.I))
                poster = (self._images(phtml, r'tgme_widget_message_video_thumb') or thumbs[index:index + 1] or thumbs[:1] or [''])[0]
                video = {
                    'id': 'telegram-video:video:%s:%s:%d' % (source['id'], urllib.parse.quote(post_path, safe=''), index),
                    'source_id': source['id'], 'source_title': source['title'],
                    'source_public_url': source['public_url'], 'source_web_url': source['web_url'],
                    'post_path': post_path, 'post_number': number, 'message_id': int(number) if number.isdigit() else number,
                    'media_index': index, 'title': self._title(overview, source['title'], number, index),
                    'overview': overview or ('%s #%s' % (source['title'], number)),
                    'url': src if playable else '', 'link': href or (TG_BASE + '/' + post_path),
                    'poster': poster, 'backdrop': poster, 'aspect_ratio': self._aspect(player),
                    'duration_text': duration, 'duration_seconds': _duration_seconds(duration),
                    'date_iso': date_iso, 'date_text': date_text, 'views_text': views,
                    'tags': tags, 'playable': playable,
                    'unavailable_reason': '' if playable else self._unsupported(phtml),
                    'resolver_url': self.resolver_url, 'cached_at': time.time(),
                }
                videos.append(video)
        return videos

    # -------------------------------------------------------------- 数据加载
    def _cache_get(self, key):
        item = self._cache.get(key)
        if not isinstance(item, dict) or time.time() - float(item.get('time', 0)) >= TG_CACHE_TTL:
            return None
        videos = item.get('videos') if isinstance(item.get('videos'), list) else None
        if videos:
            self._index_videos(videos)
        return videos

    def _cache_put(self, key, videos):
        self._cache_set(key, {'time': time.time(), 'videos': videos})

    @staticmethod
    def _unique(videos):
        out, seen = [], set()
        for item in videos:
            key = item.get('id') or '%s:%s:%s' % (item.get('source_id'), item.get('post_path'), item.get('media_index'))
            if key in seen:
                continue
            seen.add(key)
            out.append(item)
        return out

    @staticmethod
    def _sort(videos):
        return sorted(videos, key=lambda x: (int(x.get('message_id') or 0) if str(x.get('message_id') or '').isdigit() else 0,
                                             _s(x.get('id'))), reverse=True)

    def _resolver_endpoints(self):
        """返回 (list_url, resolve_url)。

        本地 tg-media-backend 使用 REST 拆分端点：/api/mtproto/list 与
        /api/mtproto/resolve；旧式单端点网关仍可用 action 字段同时处理两者。
        """
        url = _s(self.resolver_url)
        if not url:
            return '', ''
        parts = urllib.parse.urlsplit(url)
        path = parts.path.rstrip('/')
        if path.endswith('/api/mtproto/list') or path.endswith('/api/mtproto/resolve'):
            base = urllib.parse.urlunsplit((parts.scheme, parts.netloc, path.rsplit('/', 1)[0], '', ''))
            return base + '/list', base + '/resolve'
        if path.endswith('/api/mtproto'):
            base = urllib.parse.urlunsplit((parts.scheme, parts.netloc, path, '', ''))
            return base + '/list', base + '/resolve'
        if path in ('', '/'):
            base = urllib.parse.urlunsplit((parts.scheme, parts.netloc, '/api/mtproto', '', ''))
            return base + '/list', base + '/resolve'
        return url, url

    def _resolver_call(self, kind, payload):
        list_url, resolve_url = self._resolver_endpoints()
        body = dict(payload or {})
        if kind == 'list':
            target = list_url
            if list_url == resolve_url:
                body.setdefault('action', 'list')
        else:
            target = resolve_url
        if not target:
            raise RuntimeError('未配置 MTProto 解析网关')
        return self._post_json(target, body)

    def _load_via_resolver(self, source):
        if not self.resolver_url or not source.get('username'):
            return []
        data = self._resolver_call('list', {
            'action': 'list', 'library': 'telegram-video-mini-library',
            'username': source['username'], 'channel': source['username'],
            'title': source.get('title') or '', 'sourceTitle': source.get('title') or '',
            'sourceURL': source['public_url'], 'publicURL': source['public_url'], 'webURL': source['web_url'],
            'limit': self.max_videos, 'pages': self.max_pages, 'includeText': True,
        })
        rows = data.get('videos') or data.get('items') or data.get('messages') or data.get('results') or data.get('list') or []
        if not isinstance(rows, list):
            return []
        title = _s(data.get('title') or data.get('sourceTitle') or data.get('channelTitle'))
        if title and not source.get('custom_title'):
            source['title'] = title
        out = []
        for index, row in enumerate(rows):
            if not isinstance(row, dict):
                continue
            msg = row.get('messageId', row.get('message_id', row.get('id', row.get('postId', row.get('post_id')))))
            post = _s(row.get('postPath') or row.get('post_path') or row.get('path')) or ('%s/%s' % (source['username'], msg) if msg else '')
            if not post:
                continue
            text = _clean_text(row.get('text') or row.get('caption') or row.get('overview') or row.get('description'))
            tags = _split_tags(row.get('tags') or row.get('labels')) + _extract_tags(text) + source.get('default_tags', [])
            if not tags and self.include_untagged:
                tags = ['未打标签']
            if not tags:
                continue
            media_index = _int(row.get('mediaIndex', row.get('media_index', row.get('index'))), 0, 0)
            url = _s(row.get('url') or row.get('playUrl') or row.get('playbackURL') or row.get('src') or row.get('fileURL') or row.get('file_url'))
            title2 = _s(row.get('title') or row.get('name')) or self._title(text, source['title'], msg or (index + 1), media_index)
            out.append({
                'id': 'telegram-video:video:%s:%s:%d' % (source['id'], urllib.parse.quote(post, safe=''), media_index),
                'source_id': source['id'], 'source_title': source['title'], 'source_public_url': source['public_url'],
                'source_web_url': source['web_url'], 'post_path': post, 'post_number': _s(msg or post.rsplit('/', 1)[-1]),
                'message_id': msg or post.rsplit('/', 1)[-1], 'media_index': media_index,
                'title': title2[:64], 'overview': text or title2, 'url': url if re.match(r'^https?://', url, re.I) else '',
                'link': _s(row.get('link') or row.get('postURL') or row.get('postUrl')) or (TG_BASE + '/' + post),
                'poster': _s(row.get('poster') or row.get('thumbnail') or row.get('thumb') or row.get('cover') or row.get('image')),
                'backdrop': _s(row.get('backdrop') or row.get('background')),
                'aspect_ratio': _s(row.get('aspectRatio') or row.get('aspect_ratio')) or '16:9',
                'duration_text': _s(row.get('durationText') or row.get('duration_text')),
                'duration_seconds': _int(row.get('durationSeconds') or row.get('duration') or row.get('runtimeSeconds'), 0, 0),
                'date_iso': _s(row.get('dateISO') or row.get('date') or row.get('datetime') or row.get('timestamp')),
                'date_text': _s(row.get('dateText') or row.get('date_text')), 'views_text': _s(row.get('viewsText') or row.get('views') or row.get('viewCount')),
                'tags': list(dict.fromkeys(tags)), 'playable': bool(re.match(r'^https?://', url, re.I)),
                'unavailable_reason': '' if re.match(r'^https?://', url, re.I) else '需要通过 MTProto 解析网关获取真实媒体地址。',
                'resolver_url': self.resolver_url,
            })
        return self._sort(self._unique(out))[:self.max_videos]

    def _load_mt_source(self, source):
        """账号自建频道按 MTProto 读取，输出与公开源同构的视频记录。"""
        peer = _s(source.get('peer'))
        if not peer:
            return []
        data = _mt_http('/channel', {'peer': peer, 'page': 1, 'size': PAGE_SIZE}, timeout=20)
        rows = data.get('videos') if isinstance(data, dict) else None
        if not isinstance(rows, list):
            raise RuntimeError('响应中没有视频列表')
        videos = []
        for row in rows:
            poster = self._mt_pic_url('/thumb', peer=peer, msg=row.get('msg'))
            videos.append({
                'id': 'mt:%s:%s' % (peer, row.get('msg')),
                'source_id': source['id'],
                'source_title': _s(row.get('source_title')) or source.get('title', ''),
                'title': _s(row.get('title')) or 'Telegram 视频',
                'overview': _s(row.get('overview')),
                'poster': poster,
                'post_path': '%s/%s' % (peer, row.get('msg')),
                'mt': True, 'peer': peer, 'msg': row.get('msg'),
                'duration_text': _duration_text(row.get('duration_seconds')),
                'duration_seconds': _int(row.get('duration_seconds'), 0, 0),
                'date_text': _s(row.get('date_text')),
                'link': _s(row.get('link')),
                'cached_at': time.time(),
                'tags': list(source.get('default_tags') or []),
            })
        self._index_videos(videos)
        return videos

    def _load_source(self, source):
        if source.get('backend') == 'mt':
            return self._load_mt_source(source)
        if source.get('unsupported'):
            raise RuntimeError(source.get('error') or 'Telegram 链接不可用')
        if self.resolver_url and self.resolver_listing:
            try:
                rows = self._load_via_resolver(source)
                if rows:
                    self._index_videos(rows)
                    return rows
            except Exception:
                pass
        key = 'source|%s|%s|%d|%d|%s' % (source['id'], source['web_url'], self.max_pages, self.max_videos,
                                         'tagged' if self.include_untagged else 'strict')
        cached = self._cache_get(key)
        if cached is not None:
            return cached
        videos, visited, url, error = [], set(), source.get('web_url'), ''
        while url and url not in visited and len(videos) < self.max_videos and len(visited) < self.max_pages:
            visited.add(url)
            try:
                status, final_url, raw = self._fetch(url)
                text = raw.decode('utf-8', 'replace')
                if status >= 400 or not re.search(r'\bdata-post\s*=', text):
                    if self.resolver_url:
                        rows = self._load_via_resolver(source)
                        if rows:
                            return rows
                    error = (self._preview_unavailable_reason(text, source) if status < 400
                             else 'Telegram 公开预览不可用（HTTP %s），可能是私密频道或网络不可达' % status)
                    break
                title = self._page_title(text)
                if title and not source.get('custom_title'):
                    source['title'] = title
                videos.extend(self._parse_videos(text, source))
                url = self._next_url(text, source)
            except Exception as exc:
                error = str(exc)[:160]
                break
        if error:
            self._errors.append(source['title'] + '：' + error)
        videos = self._sort(self._unique(videos))[:self.max_videos]
        self._index_videos(videos)
        self._cache_put(key, videos)
        return videos

    def _all_videos(self, include_index=False):
        self._refresh_sources()
        self._errors = []
        out = []
        for source in self.sources:
            try:
                out.extend(self._load_source(source))
            except Exception as exc:
                self._errors.append(source['title'] + '：' + str(exc)[:160])
        if include_index:
            out.extend(self._indexed_videos())
        return self._sort(self._unique(out))

    def _source_by_id(self, sid):
        return next((x for x in self.sources if x.get('id') == sid), None)

    def _scope_videos(self, scope, include_index=False):
        self._refresh_sources()
        self._errors = []
        if scope == 'all':
            return self._all_videos(include_index)
        source = self._source_by_id(scope)
        if not source:
            return []
        try:
            rows = self._load_source(source)
        except Exception as exc:
            self._errors = [source['title'] + '：' + str(exc)[:160]]
            rows = []
        if include_index:
            rows.extend(self._indexed_videos(source['id']))
        return self._sort(self._unique(rows))

    def _browse_post(self, sid, post, refresh=False):
        self._refresh_sources()
        source = self._source_by_id(sid)
        if not source:
            raise ValueError('频道不存在，请返回「我的频道」重新选择。')
        post = _s(post)
        if not post.isdigit() or int(post) <= 0:
            raise ValueError('消息编号无效。')
        key = 'post|%s|%s' % (sid, post)
        entry = self._cache.get(key)
        if refresh or not isinstance(entry, dict) or time.time() - float(entry.get('time', 0)) >= TG_CACHE_TTL:
            urls = [
                TG_BASE + '/s/' + source['username'] + '/' + post,
                TG_BASE + '/' + source['username'] + '/' + post + '?embed=1',
            ]
            text, last_status, last_text = '', 0, ''
            for url in urls:
                status, _, raw = self._fetch(url)
                last_status = status
                if status != 200:
                    continue
                candidate = raw.decode('utf-8', 'replace')
                last_text = candidate
                if re.search(r'\bdata-post\s*=', candidate):
                    text = candidate
                    break
            if not text:
                if last_status != 200:
                    raise RuntimeError('请求这条消息失败（HTTP %s）。' % last_status)
                raise RuntimeError(self._preview_unavailable_reason(last_text, source))
            target = (source['username'] + '/' + post).lower()
            rows = [x for x in self._parse_videos(text, source)
                    if _s(x.get('post_path')).lower() == target]
            self._index_videos(rows)
            entry = {'time': time.time(), 'videos': rows}
            self._cache_set(key, entry)
        else:
            self._index_videos(entry.get('videos', []))
        items = [self._info('↻ 刷新本条消息', '重新读取这条公开消息', True,
                            'tg.post.refresh.' + _pack({'sid': sid, 'post': post}))]
        items += [self._video_card(x, i) for i, x in enumerate(entry.get('videos', []))]
        if not entry.get('videos'):
            items.append(self._info('这条消息没有视频', '可返回频道浏览最近视频或历史索引。'))
        return {'list': items, 'page': 1, 'pagecount': 1,
                'limit': len(items), 'total': len(items)}

    def _browse_channel(self, sid, before='', refresh=False):
        self._refresh_sources()
        source = self._source_by_id(sid)
        if not source:
            raise ValueError('频道不存在，请返回「我的频道」重新选择。')
        if source.get('unsupported'):
            raise ValueError(source['error'])
        if before and (not str(before).isdigit() or int(before) <= 0):
            raise ValueError('历史页游标无效。')
        key = 'browse|%s|%s|%d|%s' % (sid, before, self.max_pages, self.include_untagged)
        entry = self._cache.get(key)
        if refresh or not isinstance(entry, dict) or time.time() - float(entry.get('time', 0)) >= TG_CACHE_TTL:
            rows, url, visited, error = [], source['web_url'] + ('?before=' + str(before) if before else ''), set(), ''
            for _ in range(self.max_pages):
                if not url or url in visited:
                    url = ''
                    break
                visited.add(url)
                try:
                    status, final, raw = self._fetch(url)
                    text = raw.decode('utf-8', 'replace')
                    if status != 200:
                        error = '请求 Telegram 失败（HTTP %s），检查网络/代理后重试。' % status
                        break
                    if not re.search(r'\bdata-post\s*=', text):
                        error = self._preview_unavailable_reason(text, source)
                        break
                    title = self._page_title(text)
                    if title and not source['custom_title']:
                        source['title'] = title
                    rows.extend(self._parse_videos(text, source))
                    nxt = self._next_url(text, source)
                    old = (urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).get('before') or [''])[0]
                    new = (urllib.parse.parse_qs(urllib.parse.urlsplit(nxt).query).get('before') or [''])[0]
                    url = nxt if new and (not old or int(new) < int(old)) else ''
                except Exception as exc:
                    error = str(exc)[:160]
                    break
            self._index_videos(rows)
            entry = {'time': time.time(), 'videos': self._sort(self._unique(rows)), 'error': error,
                     'before': (urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).get('before') or [''])[0]}
            self._cache_set(key, entry)
        else:
            self._index_videos(entry.get('videos', []))
        items = [self._info('↻ 刷新最新视频', '重新读取频道最新消息', True, 'tg.refresh.' + sid)]
        items += [self._video_card(x, i) for i, x in enumerate(entry['videos'])]
        if not entry['videos']:
            items.append(self._info('这批消息没有视频', '可以继续加载更早消息。' if entry['before'] else '公开历史中已没有更早页面。'))
        if entry.get('error'):
            items.append(self._info('部分内容读取失败', entry['error'] + '\n已保留已读取的视频；可继续加载更早或稍后重试。'))
        if entry['before']:
            items.append(self._info('↓ 加载更早视频', '继续浏览频道历史消息', True,
                                    'tg.more.' + _pack({'sid': sid, 'before': entry['before']})))
        return {'list': items, 'page': 1, 'pagecount': 1, 'limit': len(items), 'total': len(items)}

    def _waterfall_cache_prefix(self, source, tag_filter=''):
        options = _pack({'title': source.get('title'), 'tags': source.get('default_tags') or [],
                         'include_untagged': self.include_untagged, 'tag_filter': tag_filter})
        return 'waterfall|%s|%s|' % (source['id'], options)

    def _waterfall_page_key(self, prefix, page, parent_generation):
        return '%s%d|%s' % (prefix, page, parent_generation or 'root')

    @staticmethod
    def _cache_entry_fresh(entry):
        if not isinstance(entry, dict):
            return False
        try:
            return time.time() - float(entry.get('time', 0)) < TG_CACHE_TTL
        except Exception:
            return False

    @staticmethod
    def _cache_cursor_valid(entry):
        if not isinstance(entry, dict) or not entry.get('generation') or not isinstance(entry.get('videos'), list):
            return False
        try:
            saved = float(entry.get('cursor_time', entry.get('time', 0)))
            return time.time() - saved < WATERFALL_CURSOR_TTL
        except Exception:
            return False

    def _fetch_waterfall_page(self, source, before, seen_ids, tag_filter=''):
        cursor = _s(before)
        rows, next_before = [], ''
        for _ in range(2):
            url = source['web_url'] + ('?before=' + cursor if cursor else '')
            status, _, raw = self._fetch(url)
            text = raw.decode('utf-8', 'replace')
            if status != 200:
                raise RuntimeError('请求 Telegram 失败（HTTP %s），检查网络/代理后重试。' % status)
            if not re.search(r'\bdata-post\s*=', text):
                raise RuntimeError(self._preview_unavailable_reason(text, source))
            title = self._page_title(text)
            if title and not source.get('custom_title'):
                source['title'] = title
            page_rows = self._sort(self._unique(self._parse_videos(text, source)))
            if tag_filter:
                page_rows = [row for row in page_rows if tag_filter in (row.get('tags') or [])]
            fresh = [row for row in page_rows if row.get('id') not in seen_ids]
            rows.extend(fresh)
            seen_ids.update(row.get('id') for row in fresh if row.get('id'))

            next_url = self._next_url(text, source)
            candidate = (urllib.parse.parse_qs(urllib.parse.urlsplit(next_url).query).get('before') or [''])[0]
            if candidate.isdigit() and int(candidate) > 0 and (not cursor or int(candidate) < int(cursor)):
                next_before = candidate
            else:
                next_before = ''
            if not next_before:
                break
            # Telegram albums pack several video players into one message wrapper, so
            # counting wrappers underestimates a nearly-full batch (e.g. 4 albums
            # carrying 18 videos). Use extracted video count: top up a 16-19 video
            # first batch with one more page, but keep sparse pages single-fetch and
            # keep the existing bounded skip for empty/overlap pages.
            if fresh and (len(rows) < 16 or len(rows) >= 20):
                break
            cursor = next_before
        now = time.time()
        return {'time': now, 'cursor_time': now, 'generation': secrets.token_urlsafe(12),
                'videos': self._sort(self._unique(rows)), 'next_before': next_before}

    def _waterfall_error(self, sid, page, message, cached=None, tag_filter=''):
        retry = 'tg.page.retry.' + _pack({'sid': sid, 'page': page, 'tag': tag_filter})
        items = []
        if page == 1:
            refresh_id = 'tg.refresh.' + _pack({'sid': sid, 'tag': tag_filter})
            items.append(self._info('↻ 刷新最新视频', '重新读取频道最新消息', True, refresh_id))
        cached_videos = cached.get('videos') if isinstance(cached, dict) else []
        if isinstance(cached_videos, list):
            items.extend(self._video_card(video, i) for i, video in enumerate(cached_videos)
                         if isinstance(video, dict))
        items.append(self._info('这一页读取失败', _s(message)[:240]))
        items.append(self._info('↻ 重试这一页', '网络恢复后点击重试；已显示的页面不会被清空。', True, retry))
        has_more = isinstance(cached, dict) and bool(_s(cached.get('next_before')))
        pagecount = page + 1 if has_more else page
        total = (page - 1) * PAGE_SIZE + len(items)
        if has_more:
            total = max(total + 1, page * PAGE_SIZE + 1)
        return {'list': items, 'page': page, 'pagecount': pagecount,
                'limit': PAGE_SIZE, 'total': total}

    def _browse_channel_page(self, sid, page=1, refresh=False, tag_filter=''):
        self._refresh_sources()
        source = self._source_by_id(sid)
        if not source:
            raise ValueError('频道不存在，请返回「我的频道」重新选择。')
        if source.get('unsupported'):
            raise ValueError(source['error'])
        page = _int(page, 1, 1, 100000)
        tag_filter = _s(tag_filter)[:80]
        prefix = self._waterfall_cache_prefix(source, tag_filter)
        self._load_cache()
        seen_ids = set()
        before, parent_generation, current = '', 'root', None

        for current_page in range(1, page + 1):
            key = self._waterfall_page_key(prefix, current_page, parent_generation)
            entry = self._cache.get(key)
            cursor_valid = self._cache_cursor_valid(entry)
            fresh = self._cache_entry_fresh(entry) and cursor_valid
            use_cached = fresh or (current_page < page and cursor_valid)
            if current_page == 1 and refresh:
                use_cached = False
            if not use_cached:
                try:
                    entry = self._fetch_waterfall_page(source, before, seen_ids, tag_filter)
                except Exception as exc:
                    stale = entry if current_page == page and isinstance(entry, dict) else None
                    return self._waterfall_error(
                        sid, page, '读取第 %d 页失败：%s' % (current_page, str(exc)[:180]), stale, tag_filter)
                self._index_videos(entry.get('videos', []))
                self._cache_set(key, entry, (prefix,) if current_page == 1 else ())
            else:
                for video in entry.get('videos', []):
                    if video.get('id'):
                        seen_ids.add(video['id'])
            current = entry
            if current_page < page:
                before = _s(entry.get('next_before'))
                if not before:
                    return {'list': [], 'page': page, 'pagecount': page,
                            'limit': PAGE_SIZE, 'total': (page - 1) * PAGE_SIZE}
                parent_generation = _s(entry.get('generation'))

        current = current or {'videos': [], 'next_before': ''}
        rows = current.get('videos') if isinstance(current.get('videos'), list) else []
        has_more = bool(_s(current.get('next_before')))
        items = []
        if page == 1:
            refresh_id = 'tg.refresh.' + _pack({'sid': sid, 'tag': tag_filter})
            items.append(self._info('↻ 刷新最新视频', '重新读取频道最新消息', True, refresh_id))
        items.extend(self._video_card(video, i) for i, video in enumerate(rows))
        if not rows and has_more:
            items.append(self._info('本页暂无新视频',
                                    '第 %d 批公开消息没有新视频；继续下拉会自动加载更早内容。' % page))
        elif not rows and page == 1:
            items.append(self._info('频道中暂无视频', '公开历史中暂时没有符合当前标签设置的视频。'))
        pagecount = page + 1 if has_more else page
        total = (page - 1) * PAGE_SIZE + len(items)
        if has_more:
            total = max(total + 1, page * PAGE_SIZE + 1)
        return {'list': items, 'page': page, 'pagecount': pagecount,
                'limit': PAGE_SIZE, 'total': total}

    @staticmethod
    def _tag_filter_value(extend):
        if isinstance(extend, str):
            extend = _json_value(extend, {})
        return _s(extend.get('tag'))[:80] if isinstance(extend, dict) else ''

    def _mt_call(self, fn, timeout=90):
        """在一次性事件循环里调用随包 Telethon，用完即断，不影响公开网页路径。"""
        cfg = self.mt_config
        async def _work():
            vendor = _s(os.environ.get('TG_MTVENDOR')) or os.path.join(
                os.path.dirname(os.path.abspath(__file__)), 'tgpy')
            if vendor not in sys.path:
                sys.path.insert(0, vendor)
            from telethon import TelegramClient
            client = TelegramClient(
                cfg['session'], int(cfg['api_id']), cfg['api_hash'],
                proxy=_mt_proxy_tuple(cfg.get('proxy')))
            await client.connect()
            try:
                return await fn(client)
            finally:
                await client.disconnect()
        return asyncio.run(asyncio.wait_for(_work(), timeout))

    # ------------------------------------------------------------ 账号自建频道
    def _read_account_state(self):
        try:
            with open(self._account_path, 'r', encoding='utf-8-sig') as fh:
                data = json.load(fh)
        except Exception:
            return []
        rows = data.get('channels') if isinstance(data, dict) else data
        return [row for row in (rows or []) if isinstance(row, dict) and _s(row.get('peer'))]

    def _write_account_state(self, rows):
        self._atomic_json(self._account_path, {'channels': rows, 'updated_at': time.time()})

    @staticmethod
    def _account_source_id(peer):
        return 'mt:' + _s(peer)

    def _account_sources(self):
        out = []
        for row in self._read_account_state():
            peer = _s(row.get('peer'))
            username = _s(row.get('username'))
            out.append({
                'id': self._account_source_id(peer),
                'username': username,
                'title': _s(row.get('title')) or peer,
                'custom_title': True,
                'peer': peer,
                'backend': 'mt',
                'public_url': (TG_BASE + '/' + username) if username else '',
                'web_url': '',
                'default_tags': _split_tags(row.get('tags')),
            })
        return out

    @staticmethod
    def _mt_pic_url(path, **params):
        """封面地址带版本号：尺寸/来源变了 URL 必须变，否则客户端会一直用旧缓存图。"""
        query = urllib.parse.urlencode({key: value for key, value in params.items() if _s(value)})
        version = 'lg2' if path == '/thumb' else '1'
        return '%s%s?v=%s&%s' % (_mt_service_url(), path, version, query)

    def _mt_add_account(self, link):
        if not self.mt_direct:
            raise RuntimeError('未启用账号 MTProto 读取。')
        data = _mt_http('/resolve', {'link': link}, timeout=90)
        channel = data.get('channel') if isinstance(data, dict) else None
        if not isinstance(channel, dict) or not _s(channel.get('peer')):
            raise RuntimeError('没有解析到这个频道。')
        peer = _s(channel.get('peer'))
        username = _s(channel.get('username'))
        title = _s(channel.get('title')) or username or peer
        with self._state_write_lock():
            rows = self._read_account_state()
            entry = next((row for row in rows if _s(row.get('peer')) == peer), None)
            if entry is None:
                entry = {'peer': peer, 'added_at': time.time()}
                rows.append(entry)
            entry['title'] = title
            entry['username'] = username
            entry['url'] = (TG_BASE + '/' + username) if username else ''
            self._write_account_state(rows)
        self._refresh_sources()
        _mt_start_warmup(force=True)
        return entry

    def _mt_add_accounts(self, text):
        links = _paste_links(text)
        if not links:
            return [{'ok': False, 'message': '请先粘贴频道链接。'}]
        results = []
        for link in links[:20]:
            try:
                entry = self._mt_add_account(link)
                title = _s(entry.get('title')) or _s(entry.get('peer'))
                results.append({'ok': True, 'peer': _s(entry.get('peer')),
                                'message': '已加入账号频道：%s' % title})
            except Exception as exc:
                results.append({'ok': False, 'input': link,
                                'message': '加入失败：%s' % str(exc)[:160]})
        return results

    def _mt_remove_account(self, peer):
        with self._state_write_lock():
            rows = self._read_account_state()
            kept = [row for row in rows if _s(row.get('peer')) != _s(peer)]
            if len(kept) == len(rows):
                raise ValueError('这个频道不在账号列表里。')
            self._write_account_state(kept)
        self._refresh_sources()
        _mt_start_warmup(force=True)

    def _web_avatar(self, username):
        """公开频道的头像直接用页面 og:image，省一次账号通道请求。"""
        if not username:
            return ''
        try:
            status, _, raw = self._fetch(TG_BASE + '/' + username)
            if status != 200:
                return ''
            html = raw.decode('utf-8', 'replace')
            for pattern in (r'<meta[^>]+property=["\']og:image["\'][^>]*content=["\']([^"\']+)["\']',
                            r'<meta[^>]+content=["\']([^"\']+)["\'][^>]*property=["\']og:image["\']'):
                match = re.search(pattern, html, re.I)
                if match:
                    return _abs_url(match.group(1))
        except Exception:
            pass
        return ''

    def _mt_account_items(self):
        items = [self._info('➕ 添加频道 / 群组（账号读取）',
                             '粘贴 t.me 频道链接或 @用户名加入账号列表；也可以用下一张卡从账号已有频道中挑选。',
                             True, 'mtproto.add'),
                 self._info('📥 从账号已有频道中挑选', '账号已加入的频道 / 群组，点一下即可加入列表。',
                            True, 'mtproto.import')]
        rows = self._read_account_state()
        for row in rows:
            peer = _s(row.get('peer'))
            title = _s(row.get('title')) or peer
            items.append({
                'vod_id': 'mtproto:' + _pack({'peer': peer, 'title': title}),
                'vod_name': title,
                # Images load independently; never serially fetch remote pages
                # while holding the CatVod runner's foreground request.
                'vod_pic': self._mt_pic_url('/chatpic', peer=peer),
                'vod_tag': 'folder',
                'vod_remarks': '账号频道 · %s' % (_s(row.get('username')) or peer),
                'vod_content': '通过账号权限读取：%s' % title,
            })
        if not rows:
            items.append(self._info('账号列表是空的', '点上面的「添加频道 / 群组」，或在搜索框粘贴频道链接。'))
        return items

    def _mt_dialog_items(self):
        # The chooser is a full inventory, not a 40-item slice; users select entries individually.
        try:
            data = _mt_http('/channels', {'limit': 0}, timeout=120)
            rows = data.get('channels') if isinstance(data, dict) else None
            if not isinstance(rows, list):
                raise RuntimeError('响应中没有频道列表')
        except Exception as exc:
            return {'list': [self._info('账号频道读取失败', str(exc)[:240])],
                    'page': 1, 'pagecount': 1, 'limit': 0, 'total': 0}
        items = [{
            'vod_id': 'mtproto.add.' + _s(row.get('peer')),
            'vod_name': _s(row.get('title')) or _s(row.get('peer')),
            'vod_pic': self._mt_pic_url('/chatpic', peer=row.get('peer')),
            'vod_tag': 'folder',
            'vod_remarks': '点击加入账号列表',
            'vod_content': '点击后加入「账号频道」列表',
        } for row in rows]
        if not items:
            items = [self._info('账号没有可选频道', '这里只显示账号已加入的频道 / 群组；粘贴公开链接也可以单独加入。')]
        return {'list': items, 'page': 1, 'pagecount': 1,
                'limit': len(items), 'total': len(rows)}

    def _mt_channel_page(self, peer, page):
        page = _int(page, 1, 1, 100000)
        try:
            data = _mt_http('/channel', {'peer': peer, 'page': page, 'size': PAGE_SIZE}, timeout=20)
            rows = data.get('videos') if isinstance(data, dict) else None
            if not isinstance(rows, list):
                raise RuntimeError('响应中没有视频列表')
            more = bool(data.get('has_more'))
        except Exception as exc:
            return [self._info('账号频道读取失败', str(exc)[:240])], False
        items = []
        indexed = []
        source_id = self._account_source_id(peer)
        source_title = ''
        for row in rows:
            msg = row.get('msg')
            title = _s(row.get('title')) or 'Telegram 视频'
            source_title = _s(row.get('source_title')) or source_title
            poster = self._mt_pic_url('/thumb', peer=peer, msg=msg)
            duration = _duration_text(row.get('duration_seconds'))
            items.append({
                'vod_id': 'v.' + _pack(row), 'vod_name': title,
                'vod_pic': poster, 'vod_tag': 'video',
                'vod_remarks': self._subtitle({'source_title': source_title,
                                               'duration_text': duration,
                                               'date_text': _s(row.get('date_text'))}),
                'vod_content': row.get('overview') or row.get('link') or '',
            })
            indexed.append({
                'id': 'mt:%s:%s' % (peer, msg),
                'source_id': source_id,
                'source_title': source_title,
                'title': title,
                'overview': _s(row.get('overview')),
                'poster': poster,
                'post_path': '%s/%s' % (peer, msg),
                'mt': True, 'peer': peer, 'msg': msg,
                'duration_text': duration,
                'duration_seconds': _int(row.get('duration_seconds'), 0, 0),
                'date_text': _s(row.get('date_text')),
                'link': _s(row.get('link')),
                'cached_at': time.time(),
                'tags': [],
            })
        try:
            self._index_videos(indexed)
        except Exception:
            pass
        if not items:
            items = [self._info('这一页没有视频', '可以翻到更早的消息。')]
        return items, more

    # -------------------------------------------------------------- CatVod 接口
    def homeContent(self, filter):
        self._refresh_sources()
        tags_by_source = {}
        for video in self._indexed_videos():
            sid = _s(video.get('source_id'))
            tags_by_source.setdefault(sid, set()).update(_split_tags(video.get('tags')))
        classes = [
            {'type_id': 'tg', 'type_name': '我的频道'},
            {'type_id': 'tg.manage', 'type_name': '添加 / 管理'},
            {'type_id': 'all:videos', 'type_name': '最近视频'},
            {'type_id': 'all:history', 'type_name': '历史索引'},
            {'type_id': 'all:groups', 'type_name': '视频标签'},
        ]
        if self.mt_direct:
            classes.append({'type_id': 'mtproto:channels', 'type_name': '账号频道'})
        for source in self._channel_display_sources():
            if source.get('backend') == 'mt':
                type_id = 'mtproto:' + _pack({'peer': source.get('peer'), 'title': source.get('title', '')})
            else:
                type_id = 'source:%s:all' % source['id']
            category = {'type_id': type_id, 'type_name': source['title']}
            tags = set(_split_tags(source.get('default_tags')))
            tags.update(tags_by_source.get(source['id'], set()))
            if tags:
                category['filters'] = [{'key': 'tag', 'name': '标签',
                                        'value': [{'n': '#' + tag, 'v': tag}
                                                  for tag in sorted(tags, key=lambda value: value.lower())]}]
            classes.append(category)
        classes.append({'type_id': 'help', 'type_name': '使用说明'})
        return {'class': classes, 'filters': {}, 'list': self._channel_items()}

    def homeVideoContent(self):
        return {'list': self._channel_items()}

    @staticmethod
    def _subtitle(video):
        return ' · '.join(x for x in [video.get('source_title'), video.get('duration_text'), video.get('date_text') or video.get('date_iso')]
                           if _s(x))

    def _video_card(self, video, index=0):
        direct = bool(video.get('url'))
        needs_resolve = bool(self.resolver_url) and not direct
        payload = _pack(video)
        badges = ([] if direct else (['需解析'] if needs_resolve else ['需 Telegram'])) + ['#' + x for x in (video.get('tags') or [])[:4]]
        return {
            'vod_id': 'v.' + payload, 'vod_name': video.get('title') or 'Telegram 视频',
            'vod_pic': video.get('poster') or PLACEHOLDER, 'vod_remarks': self._subtitle(video),
            'vod_tag': 'video', 'vod_content': (video.get('overview') or video.get('link') or '') +
                           ('\n' + ' · '.join(badges) if badges else ''),
        }

    def _groups(self, videos, scope):
        groups = {}
        for video in videos:
            for tag in video.get('tags') or []:
                groups.setdefault(tag, []).append(video)
        out = []
        for tag, rows in sorted(groups.items(), key=lambda kv: (kv[0] == '未打标签', -len(kv[1]), kv[0].lower())):
            tid = ('all' if scope == 'all' else 'source:' + scope) + ':tag:' + urllib.parse.quote(tag, safe='')
            first = rows[0] if rows else {}
            out.append({'vod_id': 'g.' + _pack({'tid': tid}), 'vod_name': '未打标签' if tag == '未打标签' else '#' + tag,
                        'vod_pic': first.get('poster', ''), 'vod_remarks': '%d 条视频' % len(rows),
                        'vod_tag': 'folder', 'vod_content': 'Telegram 标签：%s' % tag})
        return out

    def categoryContent(self, tid, pg, filter, extend):
        tid, page = _s(tid), _int(pg, 1, 1)
        try:
            if self.mt_direct and tid == 'mtproto:channels':
                items = self._mt_account_items()
                return {'list': items, 'page': page, 'pagecount': page, 'limit': len(items), 'total': len(items)}
            if self.mt_direct and tid == 'mtproto.add':
                url = self._open_manager()
                items = self._mt_account_items()
                items.insert(0, self._info('账号频道添加页已打开',
                                           '在打开的页面用「账号频道」区域粘贴链接，或直接在这里用搜索框粘贴 t.me 链接。\n未自动打开时可在本机浏览器访问：' + url))
                return {'list': items, 'page': page, 'pagecount': page, 'limit': len(items), 'total': len(items)}
            if self.mt_direct and tid == 'mtproto.import':
                return self._mt_dialog_items()
            if self.mt_direct and tid.startswith('mtproto.add.'):
                peer = tid[len('mtproto.add.'):]
                try:
                    entry = self._mt_add_account(peer)
                    title = _s(entry.get('title')) or peer
                    message = '已加入账号频道：%s' % title
                except Exception as exc:
                    message = '加入失败：%s' % str(exc)[:200]
                items = self._mt_account_items()
                items.insert(0, self._info(message, '下面的列表是当前账号频道。'))
                return {'list': items, 'page': page, 'pagecount': page, 'limit': len(items), 'total': len(items)}
            if self.mt_direct and tid.startswith('mtproto.remove.'):
                peer = tid[len('mtproto.remove.'):]
                self._mt_remove_account(peer)
                items = self._channel_items(True)
                return _page([self._info('已移除账号频道')] + items, 1)
            if self.mt_direct and tid.startswith('mtproto:'):
                peer = tid[len('mtproto:'):]
                if not peer.lstrip('-').isdigit():
                    payload = _unpack(peer)
                    peer = _s(payload.get('peer')) or peer
                items, more = self._mt_channel_page(peer, page)
                return {'list': items, 'page': page, 'pagecount': page + int(more),
                        'limit': len(items), 'total': len(items)}
            if tid in ('tg', 'tg.manage'):
                return _page(self._channel_items(tid == 'tg.manage'), page)
            if tid == 'tg.add.ui':
                url = self._open_manager()
                return _page([self._info('添加页已打开', '在打开的页面粘贴并添加，完成后返回「我的频道」。\n未自动打开时可在本机浏览器访问：' + url)] + self._channel_items(), 1)
            if tid.startswith('tg.remove.'):
                self._remove_channel(tid[len('tg.remove.'):])
                return _page([self._info('已移除频道')] + self._channel_items(True), 1)
            if tid.startswith('tg.post.refresh.'):
                p = _unpack(tid[len('tg.post.refresh.'):])
                return self._browse_post(p.get('sid'), p.get('post'), True)
            if tid.startswith('tg.post.'):
                p = _unpack(tid[len('tg.post.'):])
                return self._browse_post(p.get('sid'), p.get('post'))
            if tid.startswith('tg.page.retry.'):
                p = _unpack(tid[len('tg.page.retry.'):])
                return self._browse_channel_page(p.get('sid'), p.get('page', 1), False, p.get('tag', ''))
            if tid.startswith('tg.refresh.'):
                value = tid[len('tg.refresh.'):]
                p = _unpack(value)
                if p.get('sid'):
                    return self._browse_channel_page(p.get('sid'), 1, True, p.get('tag', ''))
                return self._browse_channel_page(value, 1, refresh=True)
            if tid.startswith('tg.more.'):
                p = _unpack(tid[len('tg.more.'):])
                return self._browse_channel(p.get('sid'), p.get('before'))
            m = re.fullmatch(r'source:([^:]+):(all|feed)', tid)
            if m:
                return self._browse_channel_page(m.group(1), page, False, self._tag_filter_value(extend))
        except Exception as exc:
            return _page([self._info('暂时无法完成', str(exc)[:300] + '\n也可在本源搜索框粘贴链接添加；网络受限时在添加页配置 HTTP 代理。')], 1)
        if tid == 'help':
            return _page([{'vod_id': 'help', 'vod_name': 'Telegram 视频频道使用说明', 'vod_pic': '',
                           'vod_remarks': '公开频道', 'vod_content':
                           '进入「我的频道」→「粘贴链接，添加群组 / 频道」。也可直接在本源搜索框粘贴链接添加。\n'
                           '进入频道后按 Win-Box 瀑布流向下滚动，会自动追加更早页面；失败页可以重试。\n'
                           '公开页能拿到直链的视频可直接播放；Media is too big 的视频需要配置 MTProto 解析网关。\n'
                           '私密邀请链接、关闭公开预览的频道无法通过网页读取。'}], page)
        if tid.startswith('g.'):
            tid = _unpack(tid[2:]).get('tid', 'all:groups')
        if tid in ('all:groups',) or tid.endswith(':groups'):
            scope = 'all' if tid == 'all:groups' else tid.split(':', 2)[1]
            return _page(self._groups(self._scope_videos(scope, True), scope), page)
        if tid.startswith('all:tag:') or re.match(r'^source:[^:]+:tag:', tid):
            parts = tid.split(':', 3)
            scope = 'all' if parts[0] == 'all' else parts[1]
            tag = urllib.parse.unquote(parts[-1])
            rows = [x for x in self._scope_videos(scope, True) if tag in (x.get('tags') or [])]
            return _page([self._video_card(x, i) for i, x in enumerate(rows)], page)
        if tid == 'all:history':
            rows = self._indexed_videos()
            cards = [self._video_card(x, i) for i, x in enumerate(rows)]
            if not cards:
                cards = [self._info('历史索引为空', '浏览频道或搜索后，看过的视频会保存在这里。')]
            return _page(cards, page)
        if tid in ('all:videos', 'all:feed'):
            rows = self._all_videos()
            cards = [self._video_card(x, i) for i, x in enumerate(rows)]
            cards += [self._info('频道读取失败', e) for e in self._errors]
            if not cards:
                cards = [self._info('暂时没有视频', '请先添加频道；浏览各频道可继续加载更早消息。')]
            return _page(cards, page)
        return _page([], page)

    def detailContent(self, ids):
        vid = ids[0] if isinstance(ids, (list, tuple)) and ids else ids
        vid = _s(vid)
        if vid.startswith('info.'):
            data = _unpack(vid[5:])
            return {'list': [self._info(data.get('title', ''), data.get('text', ''))]}
        if vid == 'help':
            return {'list': self.categoryContent('help', 1, False, {})['list']}
        if vid.startswith(('tg.', 'source:', 'g.')):
            return self.categoryContent(vid, 1, False, {})
        if vid.startswith('mtproto'):
            return self.categoryContent(vid, 1, False, {})
        video = _unpack(vid[2:]) if vid.startswith('v.') else {}
        if not video:
            return {'list': []}
        name = video.get('title') or 'Telegram 视频'
        payload = _pack(video)
        direct = bool(video.get('url'))
        resolver = bool(self.resolver_url or (self.mt_direct and video.get('mt')))
        play_from = 'Telegram' if direct else ('MTProto解析' if resolver else '')
        play_url = (name.replace('$', '＄').replace('#', '＃') + '$' + payload) if play_from else ''
        content = video.get('overview') or video.get('link') or ''
        if video.get('date_text') or video.get('views_text'):
            content += '\n发布时间：%s\n浏览：%s' % (video.get('date_text', ''), video.get('views_text', ''))
        if not direct:
            if resolver:
                content += '\n已配置 MTProto 解析网关：点击播放时自动解析真实视频流。'
            else:
                content += '\n' + (video.get('unavailable_reason') or '没有公开直链。')
        return {'list': [{
            'vod_id': vid, 'vod_name': name, 'vod_pic': video.get('poster', ''),
            'vod_remarks': self._subtitle(video), 'vod_content': content,
            'vod_play_from': play_from, 'vod_play_url': play_url,
        }]}

    def searchContent(self, key, quick, pg='1'):
        raw = _s(key)
        # Ordinary words still search videos; only explicit TG syntax adds a source.
        if re.search(r'(?i)(?:https?://|tg:|(?:t\.me|telegram\.me|telegram\.dog|telesco\.pe)/|[A-Za-z0-9_]+\.t\.me\b|(?<!\w)@[A-Za-z])', raw):
            try:
                results = self._add_links(raw)
                parsed = self._parse_link(raw)
                if parsed.get('post'):
                    source = self._source_by_id(_slug(parsed['username']))
                    if source:
                        return _page([self._info('打开消息 #' + parsed['post'],
                                                 '单独读取这条公开消息中的视频', True,
                                                 'tg.post.' + _pack({'sid': source['id'], 'post': parsed['post']}))], 1)
                items = []
                for result in results:
                    if result['ok']:
                        items.append(self._info(result['message'], '点击查看公开视频；公开预览可用性在打开时检查。',
                                                True, 'source:' + result['username'] + ':all'))
                    else:
                        items.append(self._info('未添加：' + result.get('input', ''), result['message']))
                if self.mt_direct and not parsed.get('post'):
                    try:
                        entry = self._mt_add_account(raw)
                        title = _s(entry.get('title')) or _s(entry.get('peer'))
                        peer = _s(entry.get('peer'))
                        items.insert(0, self._info('已加入账号频道：' + title,
                                                   '点击直接读取该频道的视频（带封面、支持翻页）。',
                                                   True, 'mtproto:' + _pack({'peer': peer, 'title': title})))
                    except Exception as exc:
                        items.append(self._info('账号频道未加入', '公开网页列表已处理；账号读取失败：' + str(exc)[:200]))
                return _page(items, 1)
            except Exception as exc:
                return _page([self._info('添加失败', str(exc)[:250])], 1)
        query = _s(key).lower()
        rows = self._all_videos(True)
        if query:
            rows = [x for x in rows if query in ' '.join([_s(x.get('title')), _s(x.get('overview')),
                                                           _s(x.get('source_title')), _s(x.get('post_path')),
                                                           ' '.join(x.get('tags') or [])]).lower()]
        cards = [self._video_card(x, i) for i, x in enumerate(rows)]
        cards += [self._info('频道读取失败', e) for e in self._errors]
        return _page(cards, pg)

    def _refresh_direct_url(self, data, url):
        post = _s(data.get('post_path'))
        if not post:
            return url
        source = self._source_by_id(data.get('source_id'))
        if not source:
            public_url = _s(data.get('source_public_url')) or (TG_BASE + '/' + post.split('/')[0])
            try:
                source = self._normalize_sources([public_url])[0]
            except Exception:
                return url
        page_url = source.get('web_url') or _s(data.get('source_web_url')) or (TG_BASE + '/s/' + post.split('/')[0])
        try:
            status, _, raw = self._fetch(page_url)
            if status != 200:
                return url
            wanted = _int(data.get('media_index'), 0)
            for fresh in self._parse_videos(raw.decode('utf-8', 'replace'), source):
                if fresh.get('post_path') == post and _int(fresh.get('media_index'), -1) == wanted:
                    new_url = _s(fresh.get('url'))
                    if new_url and new_url != url:
                        data['url'] = new_url
                        data['cached_at'] = time.time()
                        if _s(data.get('id')):
                            self._index_videos([data])
                        return new_url
        except Exception:
            pass
        return url

    def playerContent(self, flag, id, vipFlags):
        data = _unpack(id[2:] if _s(id).startswith('v.') else id)
        if not data:
            return {'parse': 0, 'url': '', 'header': {}, 'msg': '播放参数无效，请重新打开详情页'}
        url = _s(data.get('url'))
        if self.mt_direct and data.get('mt'):
            if not _mt_ensure_service():
                return {'parse': 0, 'url': '', 'header': {}, 'msg': '随包 MTProto 流服务启动失败'}
            peer = urllib.parse.quote(_s(data.get('peer')), safe='')
            msg = urllib.parse.quote(_s(data.get('msg')), safe='')
            stream = '%s/stream?peer=%s&msg=%s' % (_mt_service_url(), peer, msg)
            return {'parse': 0, 'url': stream, 'header': {}, 'playUrl': '',
                    'container': 'mp4'}
        if url and _expiring_token(url) and time.time() - _int(data.get('cached_at'), 0) > 120:
            url = self._refresh_direct_url(data, url)
        if not url:
            resolver = self.resolver_url
            if resolver:
                try:
                    post = data.get('post_path') or ''
                    source = data.get('source_public_url') or (TG_BASE + '/' + post.split('/')[0])
                    result = self._resolver_call('resolve', {
                        'library': 'telegram-video-mini-library', 'postURL': data.get('link') or (TG_BASE + '/' + post),
                        'postPath': post, 'username': post.split('/')[0], 'channel': post.split('/')[0],
                        'messageId': data.get('message_id') or data.get('post_number'),
                        'mediaIndex': int(data.get('media_index') or 0), 'title': data.get('title') or '',
                        'thumbnail': data.get('poster') or '', 'durationSeconds': data.get('duration_seconds') or 0,
                        'sourceTitle': data.get('source_title') or '', 'sourceURL': source,
                    })
                    url = _s(result.get('url') or result.get('playUrl') or result.get('playbackURL') or result.get('src'))
                    if not re.match(r'^https?://', url, re.I):
                        return {'parse': 0, 'url': '', 'header': {}, 'msg': _s(result.get('error') or result.get('message')) or '解析网关没有返回播放地址'}
                    headers = result.get('headers') or result.get('requestHeaders') or {}
                    if not isinstance(headers, dict):
                        headers = {}
                    return {'parse': 0, 'url': url, 'header': headers, 'playUrl': '',
                            'container': _s(result.get('container') or result.get('format') or result.get('ext')) or 'mp4'}
                except Exception as exc:
                    return {'parse': 0, 'url': '', 'header': {}, 'msg': str(exc)[:200]}
        if not re.match(r'^https?://', url, re.I):
            return {'parse': 0, 'url': '', 'header': {}, 'msg': 'Telegram 没有公开可播放地址'}
        return {'parse': 0, 'playUrl': '', 'url': url, 'header': {
            'Referer': data.get('source_public_url') or TG_BASE + '/',
            'Origin': TG_BASE, 'User-Agent': TG_UA, 'Accept': 'video/mp4,video/*,*/*',
        }}

    def local(self, *args, **kwargs):
        return {}


_MANAGER_HTML = r'''<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>TG 频道 · 添加与管理</title><style>
*{box-sizing:border-box}body{margin:0;background:#f2f5fa;color:#182438;font:16px/1.6 system-ui,sans-serif}
main{max-width:800px;margin:40px auto;padding:0 20px}h1{font-size:26px;margin-bottom:4px}
.muted,small{color:#596b80}.card{background:white;border:1px solid #dce4ee;border-radius:14px;padding:22px;margin:20px 0}
textarea,input{width:100%;font:inherit;border:1px solid #aebed0;border-radius:8px;padding:12px;margin:8px 0}
textarea{min-height:145px;resize:vertical}button{font:inherit;border:0;border-radius:8px;padding:9px 18px;background:#1673c9;color:white;cursor:pointer}
button:disabled{opacity:.5;cursor:wait}.remove{background:#edf2f7;color:#45556b;font-size:14px;padding:4px 12px}
.channel{display:flex;gap:8px;flex-wrap:wrap;align-items:center;justify-content:space-between;padding:12px 0;border-bottom:1px solid #eee}
.channel input{width:auto;flex:1 1 160px;margin:2px 0;padding:7px 9px}
.channel .main{flex:1 1 100%;min-width:0}.tools{display:flex;gap:8px;flex-wrap:wrap;margin:12px 0}
.status{white-space:pre-wrap;margin-top:14px}.ok{color:#167744}.bad{color:#a53328}summary{cursor:pointer}code{word-break:break-all}
</style></head><body><main><h1>添加群组 / 频道</h1>
<p class="muted">粘贴 Telegram 公开链接，添加后回到 WinBox「我的频道」即可浏览视频。</p>
<section class="card"><label for="links"><strong>频道、群组或消息链接</strong></label>
<textarea id="links" placeholder="https://t.me/telegram&#10;@durov&#10;也可以粘贴多条链接或带链接的文字"></textarea>
<button id="add">添加到我的频道</button><div id="result" class="status" role="status"></div>
<p><small>支持 t.me、telegram.me、telegram.dog、telesco.pe、用户名.t.me、@用户名、消息链接和 tg://resolve。
邀请链接、私有消息和贴纸等功能链接会说明原因，无法作为公开频道读取。</small></p></section>
<section class="card"><label for="accountLinks"><strong>账号频道（用 Telegram 账号权限读取，支持封面与翻页）</strong></label>
<textarea id="accountLinks" placeholder="https://t.me/telegram&#10;@durov"></textarea>
<button id="accountAdd">加入账号频道</button><div id="accountResult" class="status" role="status"></div>
<div id="accountChannels"></div>
<small>这里加入的频道只会被单独抓取，不会连带抓取账号里的其他群组；加入后回到 WinBox「账号频道」即可浏览。</small></section>
<section class="card"><strong>我的频道</strong><div class="tools">
<button id="export" class="remove" type="button">导出本机频道</button>
<button id="chooseImport" class="remove" type="button">导入频道备份</button>
<input id="importFile" type="file" accept=".json,application/json" style="display:none">
</div><small>导入采用合并方式，不删除未出现在备份中的频道，也不会覆盖源配置（ext）中的频道。</small>
<div id="channels"></div></section>
<details class="card"><summary>网络设置</summary><p class="muted">默认使用系统代理；如果无法访问 Telegram，可填写代理软件的 HTTP 地址。</p>
<label for="proxy">HTTP 代理（留空使用系统设置）</label><input id="proxy" placeholder="http://127.0.0.1:7890">
<button id="save">保存网络设置</button><div id="network" class="status" role="status"></div></details>
<p class="muted">只读取公开网页展示的视频。没有公开预览的群组、私密频道及未提供网页直链的大文件，不保证可播放。</p>
</main><script>
const el=id=>document.getElementById(id);
async function api(path,body){const r=await fetch(path,{method:body===undefined?'GET':'POST',
 headers:body===undefined?{}:{'Content-Type':'application/json'},body:body===undefined?undefined:JSON.stringify(body)});
 const d=await r.json();if(!r.ok||d.ok===false)throw new Error(d.error||'操作失败');return d;}
async function load(){const d=await api('state');el('proxy').value=d.proxy||'';el('channels').replaceChildren();
 if(!d.channels.length)el('channels').textContent='还没有添加频道。';
 for(const c of d.channels){const row=document.createElement('div');row.className='channel';
 const text=document.createElement('span');text.className='main';text.textContent=c.title+' · '+c.url;row.append(text);
 if(c.configured){const hint=document.createElement('small');hint.textContent='来自源配置';row.append(hint);}
 else{const n=document.createElement('input');n.value=c.title||'';n.placeholder='显示名';
 const t=document.createElement('input');t.value=(c.tags||[]).join(',');t.placeholder='标签，逗号分隔';
 const s=document.createElement('button');s.textContent='保存';s.onclick=async()=>{
 s.disabled=true;try{await api('channel',{username:c.username,name:n.value,tags:t.value});await load();}
 catch(e){el('result').textContent=e.message;s.disabled=false;}};
 const b=document.createElement('button');b.textContent='移除';b.className='remove';b.onclick=async()=>{
 b.disabled=true;try{await api('remove',{username:c.username});await load();}catch(e){el('result').textContent=e.message;b.disabled=false;}};
 row.append(n,t,s,b);}
 el('channels').append(row);}}
el('export').onclick=async()=>{try{const data=await api('export');const blob=new Blob([JSON.stringify(data,null,2)],{type:'application/json'});
 const href=URL.createObjectURL(blob);const a=document.createElement('a');a.href=href;a.download='TG频道备份.json';document.body.append(a);a.click();a.remove();
 setTimeout(()=>URL.revokeObjectURL(href),1000);el('result').textContent='本机频道备份已导出。';}catch(e){el('result').textContent=e.message;}};
el('chooseImport').onclick=()=>el('importFile').click();
el('importFile').onchange=async()=>{const file=el('importFile').files&&el('importFile').files[0];el('importFile').value='';if(!file)return;
 if(file.size>240000){el('result').textContent='备份文件超过 240 KB，请精简标签或分批导入。';return;}
 try{const payload=JSON.parse(await file.text());const data=await api('import',{payload});const r=data.result||{};
 el('result').textContent='导入完成：新增 '+(r.added||0)+'，更新 '+(r.updated||0)+'，跳过 '+(r.skipped||0)+'。';await load();}
 catch(e){el('result').textContent='导入失败：'+e.message;}};
el('add').onclick=async()=>{el('add').disabled=true;el('result').textContent='正在添加…';try{
 const d=await api('add',{text:el('links').value});el('result').replaceChildren();for(const r of d.results){
 const line=document.createElement('div');line.className=r.ok?'ok':'bad';line.textContent=r.message;el('result').append(line);}
 if(d.results.some(r=>r.ok)){const note=document.createElement('div');note.textContent='已保存。返回 WinBox，重新进入「我的频道」查看。';el('result').append(note);}await load();
 }catch(e){el('result').textContent=e.message;}finally{el('add').disabled=false;}};
async function loadAccount(){try{const d=await api('account-state');el('accountChannels').replaceChildren();
 if(!d.channels.length){el('accountChannels').textContent='账号列表为空。';return;}
 for(const c of d.channels){const row=document.createElement('div');row.className='channel';
 const text=document.createElement('span');text.className='main';text.textContent=c.title+' · '+c.username;row.append(text);
 const b=document.createElement('button');b.className='remove';b.textContent='移除';b.onclick=async()=>{b.disabled=true;
 try{await api('account-remove',{peer:c.peer});await loadAccount();}catch(e){el('accountResult').textContent=e.message;b.disabled=false;}};
 row.append(b);el('accountChannels').append(row);}}catch(e){el('accountResult').textContent=e.message;}}
el('accountAdd').onclick=async()=>{el('accountAdd').disabled=true;el('accountResult').textContent='正在解析…';try{
 const d=await api('account-add',{text:el('accountLinks').value});el('accountResult').replaceChildren();
 for(const r of (d.results||[])){const line=document.createElement('div');line.className=r.ok?'ok':'bad';line.textContent=r.message;el('accountResult').append(line);}
 await loadAccount();}catch(e){el('accountResult').textContent=e.message;}finally{el('accountAdd').disabled=false;}};
loadAccount();
el('save').onclick=async()=>{el('save').disabled=true;try{await api('settings',{proxy:el('proxy').value});
 el('network').textContent='已保存。返回 WinBox 后重新打开频道。';}catch(e){el('network').textContent=e.message;}finally{el('save').disabled=false;}};
load().catch(e=>el('result').textContent=e.message+'；若页面已过期，请回到 WinBox 重新打开添加入口。');
</script></body></html>'''


def _manager_handler(spider, token):
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def setup(self):
            super().setup()
            self.connection.settimeout(5)

        def _send(self, status, data, content_type='application/json; charset=utf-8'):
            body = data.encode('utf-8') if isinstance(data, str) else json.dumps(data, ensure_ascii=False).encode('utf-8')
            self.send_response(status)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Referrer-Policy', 'no-referrer')
            self.send_header('Content-Security-Policy', "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(body)

        def _route(self):
            host = '127.0.0.1:%d' % self.server.server_port
            prefix = '/' + token + '/'
            if self.headers.get('Host') != host or not self.path.startswith(prefix):
                self._send(403, {'ok': False, 'error': '页面地址已失效，请从 WinBox 重新打开。'})
                return None
            origin = self.headers.get('Origin')
            if origin and origin != 'http://' + host:
                self._send(403, {'ok': False, 'error': '请求来源不匹配。'})
                return None
            self.server.idle_until = time.monotonic() + 900
            return self.path[len(prefix):]

        def do_GET(self):
            route = self._route()
            if route is None:
                return
            try:
                if route == '':
                    self._send(200, _MANAGER_HTML, 'text/html; charset=utf-8')
                elif route == 'state':
                    spider._refresh_sources()
                    configured = {x['id'] for x in spider._configured}
                    self._send(200, {'ok': True, 'proxy': spider._read_state().get('proxy', ''),
                                    'channels': [{'title': x['title'], 'username': x['username'],
                                                  'url': x['public_url'], 'configured': x['id'] in configured,
                                                  'tags': x.get('default_tags') or []}
                                                 for x in spider.sources]})
                elif route == 'export':
                    self._send(200, spider._export_channels())
                elif route == 'account-state':
                    self._send(200, {'ok': True, 'channels': [
                        {'peer': _s(row.get('peer')), 'title': _s(row.get('title')),
                         'username': _s(row.get('username'))}
                        for row in spider._read_account_state()]})
                else:
                    self._send(404, {'ok': False, 'error': '页面不存在。'})
            except Exception as exc:
                self._send(500, {'ok': False, 'error': '读取失败：' + str(exc)[:200]})

        def do_POST(self):
            route = self._route()
            if route is None:
                return
            try:
                size = int(self.headers.get('Content-Length') or 0)
                max_size = 262144 if route == 'import' else 65536
                if not 0 < size <= max_size or self.headers.get_content_type() != 'application/json':
                    self._send(400, {'ok': False, 'error': '输入格式无效或内容太长。'})
                    return
                data = json.loads(self.rfile.read(size).decode('utf-8'))
                if not isinstance(data, dict):
                    raise ValueError('输入格式无效。')
                if route == 'add':
                    self._send(200, {'ok': True, 'results': spider._add_links(data.get('text', ''))})
                elif route == 'remove':
                    spider._remove_channel(data.get('username', ''))
                    self._send(200, {'ok': True})
                elif route == 'channel':
                    spider._update_channel(data.get('username', ''), data.get('name', ''), data.get('tags', ''))
                    self._send(200, {'ok': True})
                elif route == 'import':
                    self._send(200, {'ok': True, 'result': spider._import_channels(data.get('payload'))})
                elif route == 'account-add':
                    self._send(200, {'ok': True, 'results': spider._mt_add_accounts(data.get('text', ''))})
                elif route == 'account-remove':
                    spider._mt_remove_account(data.get('peer', ''))
                    self._send(200, {'ok': True})
                elif route == 'settings':
                    spider._save_proxy(data.get('proxy', ''))
                    self._send(200, {'ok': True})
                else:
                    self._send(404, {'ok': False, 'error': '操作不存在。'})
            except Exception as exc:
                self._send(400, {'ok': False, 'error': '未保存：' + str(exc)[:200]})
    return Handler

