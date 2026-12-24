# -*- coding: utf-8 -*-
# 本文件只提供通用技术实现：造铲子，不评判用它挖什么。
# 不因名称、标题、描述等文字信息判定内容或用途；用途与判断权归使用者。
"""
磁力（BT）粘贴播放源 —— 走 Win-Box 内置的 aria2c 引擎 + /bt 边下边播。

用法：切到「磁力」源，在搜索框粘贴 magnet:?...，点开即播。
    · mp4/m4v/webm → 内置播放器直接播（/bt 中继 + piece 门控）；
    · mkv/avi/HEVC 等 → 交给配置页「磁力外部播放器」（PotPlayer/VLC/mpv 自动探测）。
只做「把 magnet 交回播放器」这一件事，真正的下载/取流由 Win-Box 主进程完成。
"""
import base64
import hashlib
import http.cookiejar
import json
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
try:
    import html as _html
except Exception:
    _html = None

_MAGNET_RE = re.compile(r'[?&]dn=([^&]+)', re.I)
_BTIH_RE = re.compile(r'btih:([0-9a-fA-F]{40}|[A-Za-z2-7]{32})', re.I)


def _load_market_class():
    """Import the market adapter from beside this script.

    The py runner adds only the script's own directory to sys.path, and the
    process cwd is Win-Box's, not ours — so import by file location to be safe.
    """
    try:
        from bitcomet_market import Market
        return Market
    except ImportError:
        pass
    here = os.path.dirname(os.path.abspath(__file__))
    if here and here not in sys.path:
        sys.path.insert(0, here)
    from bitcomet_market import Market
    return Market


def _b64e(text):
    return base64.urlsafe_b64encode(text.encode('utf-8')).decode('ascii').rstrip('=')


def _b64d(text):
    return base64.urlsafe_b64decode(text + '=' * (-len(text) % 4)).decode('utf-8', 'replace')


# ------------------------------------------------------------------ torrent 解析
def _bdecode(data, pos=0):
    """极简 bencode 解码：返回 (value, next_pos)，key/bytes 保持 bytes。"""
    c = data[pos:pos + 1]
    if c == b'i':
        end = data.index(b'e', pos + 1)
        return int(data[pos + 1:end]), end + 1
    if c == b'l':
        pos += 1
        out = []
        while data[pos:pos + 1] != b'e':
            value, pos = _bdecode(data, pos)
            out.append(value)
        return out, pos + 1
    if c == b'd':
        pos += 1
        out = {}
        while data[pos:pos + 1] != b'e':
            key, pos = _bdecode(data, pos)
            value, pos = _bdecode(data, pos)
            out[key] = value
        return out, pos + 1
    match = re.match(rb'(\d+):', data[pos:])
    if not match:
        raise ValueError('torrent 格式错误（bencode 位置 %d）' % pos)
    size = int(match.group(1))
    start = pos + match.end()
    return data[start:start + size], start + size


def _text_of(value):
    if isinstance(value, bytes):
        for enc in ('utf-8', 'gbk', 'latin-1'):
            try:
                return value.decode(enc).strip()
            except UnicodeDecodeError:
                pass
    return str(value or '').strip()


def _torrent_meta(raw):
    """从 .torrent 原始字节提取 (infoHash, 名称, tracker 列表)。"""
    if not raw or raw[:1] != b'd':
        raise ValueError('不是有效的 .torrent 文件')
    meta, _ = _bdecode(raw)
    if not isinstance(meta, dict) or b'info' not in meta:
        raise ValueError('torrent 缺少 info 字段')
    # infoHash = SHA1(info 字段的原始 bencode 字节)
    pos, info_raw = 1, None
    while pos < len(raw) and raw[pos:pos + 1] != b'e':
        key, pos = _bdecode(raw, pos)
        value_start = pos
        _, pos = _bdecode(raw, pos)
        if key == b'info':
            info_raw = raw[value_start:pos]
            break
    if not info_raw:
        raise ValueError('torrent 的 info 字段无法定位')
    info_hash = hashlib.sha1(info_raw).hexdigest()
    info = meta.get(b'info') or {}
    name = _text_of(info.get(b'name')) if isinstance(info, dict) else ''
    trackers = []
    announce = _text_of(meta.get(b'announce'))
    if announce:
        trackers.append(announce)
    for tier in (meta.get(b'announce-list') or []):
        if not isinstance(tier, (list, tuple)):
            continue
        for item in tier:
            tracker = _text_of(item)
            if tracker and tracker not in trackers:
                trackers.append(tracker)
    return info_hash, name, trackers


def _torrent_to_magnet(raw):
    info_hash, name, trackers = _torrent_meta(raw)
    parts = ['xt=urn:btih:' + info_hash]
    if name:
        parts.append('dn=' + urllib.parse.quote(name))
    for tracker in trackers[:12]:
        parts.append('tr=' + urllib.parse.quote(tracker, safe=''))
    return 'magnet:?' + '&'.join(parts)


def _b32_to_hex(b32):
    """base32 的 btih（32 字符）→ 40 位十六进制；失败返回空串。"""
    alphabet = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ234567'
    bits = ''
    for ch in str(b32 or '').upper():
        v = alphabet.find(ch)
        if v < 0:
            return ''
        bits += format(v, '05b')
    out = ''
    for i in range(0, 160 - 3, 4):
        out += format(int(bits[i:i + 4], 2), 'x')
    return out if len(out) == 40 else ''


def _bt_cache_dirs():
    """可能存放 aria2 元数据（<infohash>.torrent）的目录。

    - 桌面：<data>/imports/py/<uuid>/magnet.py → 上溯 3 层是 <data>，缓存是 <data>/winbox-cache/bt
    - 手机：源被加载到应用私有目录，缓存通常是同级的 bt/ 或 app_flutter/bt
    只做「存在即用」，全都不存在就当没有，不影响其它逻辑。
    """
    # Desktop bridge is authoritative; never discover or inspect host cache trees.
    if os.environ.get('WINBOX_BT_TOKEN'):
        return []
    roots = []
    try:
        here = os.path.dirname(os.path.abspath(__file__))
    except Exception:
        here = ''
    cur = here
    for _ in range(5):
        if not cur:
            break
        roots.append(cur)
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    outs = []
    for r in roots:
        for sub in ('bt', 'winbox-cache/bt', 'files/bt', 'app_flutter/bt', 'cache/bt'):
            p = os.path.join(r, *sub.split('/'))
            if p not in outs:
                outs.append(p)
    return outs


_VIDEO_EXTS = {'mp4', 'm4v', 'mkv', 'avi', 'ts', 'm2ts', 'mov', 'webm', 'flv', 'wmv', 'mpg', 'mpeg', 'rmvb'}


def _ext_of(name):
    base = str(name or '').split('/')[-1].split('\\')[-1]
    dot = base.rfind('.')
    return base[dot + 1:].lower() if dot > 0 else ''


def _is_video_file(name):
    return _ext_of(name) in _VIDEO_EXTS


def _stem(name):
    base = str(name or '').split('/')[-1].split('\\')[-1]
    ext = _ext_of(base)
    return base[:len(base) - len(ext) - 1] if ext else base


def _natural_key(name):
    """EP2 排在 EP10 前面。"""
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r'(\d+)', str(name or ''))]


def _app_request(route, query=None, data=None, timeout=4):
    """Versioned private bridge; no cache probing and no payload authority."""
    token = os.environ.get('WINBOX_BT_TOKEN') or ''
    if not token:
        return {'ok': False, 'ready': False, 'status': 'unsupported', 'error': '需要新版宿主精确选片能力'}
    base = os.environ.get('WINBOX_PLAYER_BASE') or 'http://127.0.0.1:9978'
    url = base + route + (('?' + urllib.parse.urlencode(query)) if query else '')
    try:
        req = urllib.request.Request(url, data=data, headers={
            'User-Agent': 'winbox-magnet/2', 'Authorization': 'Bearer ' + token,
            'Content-Type': 'application/x-bittorrent'})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=timeout) as resp:
            return json.loads(resp.read(4 * 1024 * 1024).decode('utf-8'))
    except urllib.error.HTTPError as exc:
        try:
            return json.loads(exc.read(65536).decode('utf-8'))
        except Exception:
            return {'ok': False, 'ready': False, 'status': 'failed', 'error': '宿主接口拒绝请求：%s' % exc.code}
    except Exception as exc:
        return {'ok': False, 'ready': False, 'status': 'failed', 'error': '宿主接口不可用：%s' % exc}


def _app_capabilities():
    return _app_request('/bt/capabilities')


def _app_resolve(magnet, wait_ms=1500):
    return _app_request('/bt/resolve', {'magnet': magnet, 'wait': int(wait_ms)},
                        timeout=max(3.0, wait_ms / 1000.0 + 2.5))


# ------------------------------------------------------------------ PikPak 内容索引（只读清单，不占网盘空间）
_PIKPAK_API = 'https://api-drive.mypikpak.com'
_PIKPAK_USER = 'https://user.mypikpak.com'
_PIKPAK_CLIENT_ID = 'YUMx5nI8ZU8Ap8pm'
_PIKPAK_DEVICE_ID = '9e8c121ebc0b409e85cc72cb2d424b54'
_PIKPAK_CAPTCHA_SIGN = '1.00d38b84b3231b2ac78b41091c11e5ca'
_PIKPAK_CAPTCHA_TS = '1758527222654'


def _pikpak_index_credentials(ext=None):
    """只读取本机 PikPak 源已配置的 token/proxy；禁止打印或回写。"""
    ext = ext if isinstance(ext, dict) else {}
    token = str(ext.get('pikpak_token') or ext.get('token') or '').strip()
    proxy = str(ext.get('pikpak_proxy') or '').strip()
    if token and proxy:
        return token, proxy
    # WinBox 安装根 data/user-config.json；仅读取 pikpak 源 ext。
    here = os.path.dirname(os.path.abspath(__file__)) if '__file__' in globals() else os.getcwd()
    for _ in range(6):
        cfg = os.path.join(here, 'data', 'user-config.json')
        if os.path.isfile(cfg):
            try:
                with open(cfg, 'r', encoding='utf-8-sig') as fh:
                    outer = json.load(fh)
                inner = json.loads(outer['user-config']) if isinstance(outer, dict) and isinstance(outer.get('user-config'), str) else outer
                for site in (inner.get('sources') or []) if isinstance(inner, dict) else []:
                    if not isinstance(site, dict) or site.get('key') != 'pikpak':
                        continue
                    pext = site.get('ext')
                    if isinstance(pext, str) and pext.strip().startswith('{'):
                        pext = json.loads(pext)
                    if isinstance(pext, dict):
                        if not token:
                            token = str(pext.get('token') or '').strip()
                        if not proxy:
                            proxy = str(pext.get('proxy') or '').strip()
                    return token, proxy
            except Exception:
                return token, proxy
        parent = os.path.dirname(here)
        if parent == here:
            break
        here = parent
    return token, proxy


def _pikpak_captcha_token(opener, timeout):
    payload = {
        'client_id': _PIKPAK_CLIENT_ID, 'action': 'POST:/drive/v1/resource/list',
        'device_id': _PIKPAK_DEVICE_ID, 'captcha_token': '',
        'meta': {'captcha_sign': _PIKPAK_CAPTCHA_SIGN, 'client_version': 'undefined',
                 'package_name': 'drive.mypikpak.com', 'user_id': '',
                 'timestamp': _PIKPAK_CAPTCHA_TS},
    }
    req = urllib.request.Request(_PIKPAK_USER + '/v1/shield/captcha/init',
                                 data=json.dumps(payload).encode('utf-8'), method='POST',
                                 headers={'Content-Type': 'application/json',
                                          'x-client-id': _PIKPAK_CLIENT_ID,
                                          'x-device-id': _PIKPAK_DEVICE_ID})
    with opener.open(req, timeout=timeout) as resp:
        obj = json.loads(resp.read(65536).decode('utf-8', 'replace'))
    return str((obj or {}).get('captcha_token') or '')


def _pikpak_index_resolve(magnet, token, proxy='', timeout=4.0, opener=None):
    """按磁力查 PikPak 内容索引，返回扁平文件树；未收录返回 None，不创建任何网盘文件。"""
    if not token or not str(magnet or '').strip().lower().startswith('magnet:'):
        return None
    token = token if token.lower().startswith('bearer ') else 'Bearer ' + token
    if opener is None:
        handler = urllib.request.ProxyHandler({'http': proxy, 'https': proxy}) if proxy else urllib.request.ProxyHandler({})
        opener = urllib.request.build_opener(handler)
    try:
        captcha = _pikpak_captcha_token(opener, min(timeout, 3.0))
    except Exception:
        return None
    body = json.dumps({'urls': magnet, 'page_size': 500, 'thumbnail_type': 'FROM_HASH'}).encode('utf-8')
    headers = {'accept': 'application/json', 'Content-Type': 'application/json',
               'x-client-id': _PIKPAK_CLIENT_ID, 'x-device-id': _PIKPAK_DEVICE_ID,
               'authorization': token}
    if captcha:
        headers['x-captcha-token'] = captcha
    req = urllib.request.Request(_PIKPAK_API + '/drive/v1/resource/list', data=body,
                                 headers=headers, method='POST')
    try:
        with opener.open(req, timeout=timeout) as resp:
            obj = json.loads(resp.read(2 * 1024 * 1024).decode('utf-8', 'replace'))
    except Exception:
        return None
    listing = (obj.get('list') or {}) if isinstance(obj, dict) else {}
    top = [x for x in (listing.get('resources') or []) if isinstance(x, dict)]
    if not top:
        return None
    single_root = len(top) == 1 and top[0].get('is_dir') is True
    files = []

    def collect(rows, prefix, level=0):
        if level > 16:
            return
        for row in rows:
            if not isinstance(row, dict):
                continue
            name = str(row.get('name') or '').strip()
            if not name:
                continue
            path = (prefix + '/' + name) if prefix else name
            if row.get('is_dir') is True:
                collect(((row.get('dir') or {}).get('resources') or []), path, level + 1)
                continue
            meta = row.get('meta') if isinstance(row.get('meta'), dict) else {}
            raw_hash = str(meta.get('hash') or '').strip().upper()
            files.append({'path': path, 'name': name, 'size': str(row.get('file_size') or '0'),
                          'gcid': raw_hash})
    if single_root:
        collect(((top[0].get('dir') or {}).get('resources') or []), '')
    else:
        collect(top, '')
    if not files or not any(f['gcid'] for f in files):
        return None
    return {'name': str(top[0].get('name') or '').strip(), 'files': files,
            'truncated': bool(listing.get('next_page_token'))}


def _humansize(num):
    try:
        n = float(num)
    except Exception:
        return '-'
    for unit in ('B', 'KB', 'MB', 'GB'):
        if n < 1024:
            return ('%d %s' % (n, unit)) if unit in ('B', 'KB') else ('%.2f %s' % (n, unit))
        n /= 1024.0
    return '%.2f TB' % n


def _torrent_files(raw):
    """从种子字节取出文件清单：[(路径, 字节)]。单文件种子返回一条。"""
    meta, _ = _bdecode(raw)
    if not isinstance(meta, dict):
        return []
    info = meta.get(b'info') or {}
    if not isinstance(info, dict):
        return []
    name = _text_of(info.get(b'name'))
    out = []
    files = info.get(b'files')
    if isinstance(files, list):
        for item in files:
            if not isinstance(item, dict):
                continue
            try:
                length = int(item.get(b'length') or 0)
            except Exception:
                length = 0
            parts = [_text_of(x) for x in (item.get(b'path') or [])]
            rel = '/'.join([p for p in parts if p])
            out.append((rel or name, length))
    else:
        try:
            length = int(info.get(b'length') or 0)
        except Exception:
            length = 0
        if length:
            out.append((name, length))
    return out


def _cached_torrent_path(info_hash):
    """在同一次播放之后，aria2 会把 <infohash>.torrent 落到 bt 缓存里。"""
    ih = str(info_hash or '').lower()
    if len(ih) == 32:
        ih = _b32_to_hex(ih)
    if len(ih) != 40:
        return ''
    for d in _bt_cache_dirs():
        for name in (ih, ih.upper()):
            p = os.path.join(d, name + '.torrent')
            if os.path.isfile(p):
                return p
    return ''


def _cached_torrent_name(info_hash):
    """用它反查真实片名：裸磁链没有 dn=，这是唯一可靠且不依赖外网的来源。"""
    path = _cached_torrent_path(info_hash)
    if not path:
        return ''
    try:
        with open(path, 'rb') as fh:
            _hash, title, _tr = _torrent_meta(fh.read())
        return (title or '').strip()
    except Exception:
        return ''


def _cached_torrent_files(info_hash):
    path = _cached_torrent_path(info_hash)
    if not path:
        return []
    try:
        with open(path, 'rb') as fh:
            return _torrent_files(fh.read())
    except Exception:
        return []


def _read_torrent(text):
    """输入 -> torrent 原始字节：支持本地路径 / file:// / http(s) URL。"""
    text = str(text or '').strip().strip('"').strip("'")
    if re.match(r'^https?://', text, re.I):
        req = urllib.request.Request(text, headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'})
        with urllib.request.urlopen(req, timeout=25) as resp:
            raw = resp.read(16 * 1024 * 1024 + 1)
            if len(raw) > 16 * 1024 * 1024:
                raise ValueError('种子超过 16 MiB 上限')
            return raw
    if text.lower().startswith('file:///'):
        text = urllib.parse.unquote(text[8:])
    if not os.path.isfile(text):
        raise ValueError('找不到 torrent 文件：%s' % text)
    with open(text, 'rb') as fh:
        raw = fh.read(16 * 1024 * 1024 + 1)
        if len(raw) > 16 * 1024 * 1024:
            raise ValueError('种子超过 16 MiB 上限')
        return raw


# ------------------------------------------------------------------ 网络抓取（TG 频道 / 资源站）
def _unescape(text):
    if _html is not None:
        try:
            return _html.unescape(text)
        except Exception:
            pass
    return (text.replace('&amp;', '&').replace('&#39;', "'")
            .replace('&quot;', '"').replace('&lt;', '<').replace('&gt;', '>'))


def _magnets_in(text):
    """从文本/HTML 抓 magnet:?xt= 链接（兼容 ? 被转义成 &#63; / &quest;）。"""
    out = []
    pattern = (r'magnet:(?:\?|&#63;|&quest;|%3F)xt=urn:btih:'
               r'[0-9a-fA-F]{40}|magnet:(?:\?|&#63;|&quest;|%3F)xt=urn:btih:[A-Za-z2-7]{32}')
    for match in re.finditer(pattern, text, re.I):
        url = _unescape(match.group(0)).replace('&#63;', '?').replace('%3F', '?').replace('&quest;', '?')
        tail = re.match(r'[^"\s<>]+', text[match.end():])
        if tail:
            url += _unescape(tail.group(0))
        url = url.rstrip('.,;)')
        if url not in out:
            out.append(url)
    return out


def _title_near(text, pos, fallback=''):
    seg = _unescape(text[max(0, pos - 400):pos])
    seg = re.sub(r'<br\\s*/?>', ' ', seg, flags=re.I)
    seg = re.sub(r'<[^>]+>', ' ', seg)
    seg = re.sub(r'\\s+', ' ', seg).strip()
    return seg[-70:].strip() or fallback


class Spider(object):
    def __init__(self):
        self.ext = {}
        self.proxy = ''
        self.channels = []
        self.site_urls = []
        self.tg_pages = 2
        self.timeout = 20
        self._cache = {}
        self._opener = None
        self._state = {'recent': []}
        self._state_path = ''
        self.remember_recent = True
        self.market = None
        self.market_auto = False
        self.market_error = ''
        self._market_synced_at = 0.0

    def init(self, ext):
        # runner 可能传 JSON 字符串（常驻模式 rest[0] 是 str），也可能是 dict
        if isinstance(ext, str):
            try:
                ext = json.loads(ext)
            except Exception:
                ext = {}
        self.ext = ext or {}
        self.proxy = str(self.ext.get('proxy') or '').strip()
        self.channels = self._parse_list(self.ext.get('channels'))
        self.site_urls = self._parse_list(self.ext.get('site_urls') or self.ext.get('site_url'))
        self.tg_pages = max(1, int(self.ext.get('tg_pages') or 2))
        self.timeout = int(self.ext.get('timeout') or 20)
        self.remember_recent = str(self.ext.get('remember', '1')).strip().lower() not in ('0', 'false', 'no', 'off')
        self._load_state()
        self.market = None
        source = str(self.ext.get('bitcomet_db') or '').strip()
        self.market_auto = str(self.ext.get('market_auto', '0')).lower() in ('1', 'true', 'yes')
        if source:
            try:
                market_class = _load_market_class()
                here = self._state_base()
                index = self.ext.get('market_index') or os.path.join(here, 'bitcomet-market.db')
                self.market = market_class(source, index)
            except (ImportError, ValueError, OSError):
                self.market_error = '市场适配器未安装或路径配置不正确'
    def _market_query(self, keyword='', page=1, sort='added', category=''):
        if self.market_auto:
            # 翻页/连搜不应各同步一次：进程内 10 分钟节流，失败也退避，避免卡住 UI。
            now = time.time()
            if now - self._market_synced_at >= 600:
                self._market_synced_at = now
                try:
                    self.market.sync()
                except Exception:
                    self.market_error = '市场自动同步失败'
        result = self.market.query(keyword, page=page, sort=sort, category=category)
        return {'page': result['page'], 'pagecount': result['pagecount'], 'limit': result['limit'],
                'total': result['total'], 'list': [self._market_item(row) for row in result['items']],
                'market_status': result['status']}

    def _market_categories(self):
        """[(raw_category, count)] straight from the index adapter."""
        return self.market.categories()

    @staticmethod
    def _market_category_label(name):
        """BitComet stores English slugs; show the app's Chinese wording."""
        label = {'video': '视频', 'music': '音乐', 'picture': '图片',
                 'software': '软件', 'other': '其他'}.get(str(name).lower())
        return label or (str(name).strip() or '其他')

    @staticmethod
    def _market_item(row):
        return {'vod_id': 'm.' + _b64e(row['magnet']), 'vod_name': row['title'],
                'vod_pic': '', 'vod_remarks': 'BitComet · ' + _humansize(row['size']),
                'vod_content': 'BitComet 种子市场（条目不保证有做种者）\n大小：' + _humansize(row['size']) +
                               '\n分类：' + row['category'] + '\n磁力：' + row['magnet']}

    @staticmethod
    def _parse_list(value):
        if isinstance(value, str):
            parts = re.split(r'[,，&|\\s]+', value)
        elif isinstance(value, (list, tuple)):
            parts = [str(x) for x in value]
        else:
            parts = []
        out = []
        for part in parts:
            name = str(part).strip()
            if not name:
                continue
            name = re.sub(r'^https?://t\\.me/(s/)?', '', name, flags=re.I).lstrip('@').strip('/')
            if name and name not in out:
                out.append(name)
        return out

    def _build_opener(self):
        handlers = []
        if self.proxy:
            handlers.append(urllib.request.ProxyHandler({'http': self.proxy, 'https': self.proxy}))
        else:
            handlers.append(urllib.request.ProxyHandler({}))
        handlers.append(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        self._opener = urllib.request.build_opener(*handlers)

    def _fetch(self, url):
        if self._opener is None:
            self._build_opener()
        req = urllib.request.Request(url, headers={
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36',
            'Accept': 'text/html,text/plain,*/*'})
        with self._opener.open(req, timeout=self.timeout) as resp:
            return resp.read()

    def _cached(self, key, ttl, fn):
        hit = self._cache.get(key)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
        try:
            value = fn()
        except Exception as exc:
            print('[magnet] 抓取失败 %s: %s' % (key, str(exc)[:120]))
            return []
        self._cache[key] = (time.time(), value)
        return value

    def _tg_scan(self, channel):
        def load():
            out = []
            url = 'https://t.me/s/%s' % urllib.parse.quote(channel)
            for _ in range(self.tg_pages):
                text = self._fetch(url).decode('utf-8', 'replace')
                if 'tgme_widget_message_wrap' not in text and '/s/' not in url:
                    break
                for mg in _magnets_in(text):
                    out.append({'u': mg, 'n': _title_near(text, text.find(mg[:60])), 'ch': channel})
                match = re.search(r'<link[^>]+rel="prev"[^>]+href="([^"]+)"', text, re.I)
                if not match:
                    break
                nxt = _unescape(match.group(1))
                url = nxt if nxt.startswith('http') else 'https://t.me' + nxt
            seen, uniq = set(), []
            for item in out:
                if item['u'] in seen:
                    continue
                seen.add(item['u'])
                uniq.append(item)
            return uniq
        return self._cached('tg.' + channel, 300, load)

    def _site_scan(self, url):
        def load():
            text = self._fetch(url).decode('utf-8', 'replace')
            out = []
            for mg in _magnets_in(text):
                out.append({'u': mg, 'n': _title_near(text, text.find(mg[:60])), 'ch': '资源站'})
            seen, uniq = set(), []
            for item in out:
                if item['u'] in seen:
                    continue
                seen.add(item['u'])
                uniq.append(item)
            return uniq
        return self._cached('site.' + url, 300, load)

    # ------------------------------------------------------------------ 记录（与 PikPak 源对齐）
    def _state_base(self):
        try:
            return os.path.dirname(os.path.abspath(__file__))
        except Exception:
            return os.getcwd()

    def _load_state(self):
        path = os.path.join(self._state_base(), 'magnet-state.json')
        legacy = os.path.join(tempfile.gettempdir(), 'winbox-magnet-state.json')
        try:
            writable = os.access(os.path.dirname(path), os.W_OK)
        except Exception:
            writable = False
        self._state_path = path if writable else legacy
        try:
            if os.path.isfile(self._state_path):
                with open(self._state_path, 'r', encoding='utf-8-sig') as fh:
                    obj = json.load(fh)
                if isinstance(obj, dict):
                    recent = obj.get('recent')
                    self._state['recent'] = recent if isinstance(recent, list) else []
        except Exception as exc:
            print('[magnet] 读取解析记录失败：%s' % str(exc)[:80])

    def _save_state(self):
        if not self._state_path:
            return
        try:
            with open(self._state_path, 'w', encoding='utf-8') as fh:
                json.dump(self._state, fh, ensure_ascii=False)
        except Exception as exc:
            print('[magnet] 保存解析记录失败：%s' % str(exc)[:80])

    @staticmethod
    def _is_placeholder_name(name):
        text = str(name or '').strip()
        return (not text) or text == '磁力链接' or text.startswith('磁力 ')

    def _remember(self, magnet, name=None):
        """记一条解析记录：同一磁链只保留一条，占位名不覆盖真实名。"""
        if not self.remember_recent or not magnet:
            return
        recent = [x for x in (self._state.get('recent') or []) if isinstance(x, dict)]
        old_name = ''
        for item in recent:
            if item.get('u') == magnet:
                old_name = str(item.get('n') or '')
                break
        new_name = str(name or '').strip() or self._name(magnet)
        if self._is_placeholder_name(new_name) and old_name and not self._is_placeholder_name(old_name):
            new_name = old_name
        kept = [x for x in recent if x.get('u') != magnet]
        kept.insert(0, {'u': magnet, 'n': new_name, 't': int(time.time())})
        self._state['recent'] = kept[:60]
        self._save_state()

    def _forget_recent(self, indexes=None):
        recent = [x for x in (self._state.get('recent') or []) if isinstance(x, dict)]
        if indexes is None:
            count = len(recent)
            self._state['recent'] = []
        else:
            drop = set(int(i) for i in indexes)
            kept = [item for i, item in enumerate(recent) if i not in drop]
            count = len(recent) - len(kept)
            self._state['recent'] = kept
        self._save_state()
        return count

    @staticmethod
    def _info_item(name, content, remarks='', vid='help'):
        return {'vod_id': vid, 'vod_name': name, 'vod_pic': '',
                'vod_remarks': remarks, 'vod_content': content}

    def _recent_items(self):
        out = []
        dirty = False
        for entry in (self._state.get('recent') or []):
            if not isinstance(entry, dict):
                continue
            magnet = str(entry.get('u') or '')
            if not magnet:
                continue
            name = str(entry.get('n') or '')
            # 上次存的是占位名：现在缓存里可能已经有真实片名了，顺手升级并落盘
            if self._is_placeholder_name(name):
                better = self._name(magnet)
                if better and not self._is_placeholder_name(better):
                    name = better
                    entry['n'] = better
                    dirty = True
            if not name:
                name = self._name(magnet)
            ts = int(entry.get('t') or 0)
            when = time.strftime('%m-%d %H:%M', time.localtime(ts)) if ts else ''
            out.append({
                'vod_id': 'n.' + _b64e(magnet),
                'vod_name': name[:80],
                'vod_pic': '',
                'vod_remarks': (when + ' · 磁力') if when else '磁力',
                'vod_content': '磁力链接：\n' + magnet,
            })
        if dirty:
            self._save_state()
        return out

    @staticmethod
    def _cache_torrent(raw):
        """种子落本地缓存（<infohash>.torrent），供下次取片名、免重复解析。"""
        try:
            info_hash, _name, _tr = _torrent_meta(raw)
        except Exception:
            return ''
        if len(info_hash) != 40:
            return ''
        for d in _bt_cache_dirs():
            if not os.path.isdir(d):
                continue
            try:
                path = os.path.join(d, info_hash.lower() + '.torrent')
                if os.path.isfile(path):
                    return path
                with open(path, 'wb') as fh:
                    fh.write(raw)
                return path
            except Exception:
                continue
        return ''

    # ------------------------------------------------------------------ CatVod
    def homeContent(self, filter):
        classes = [{'type_id': 'recent', 'type_name': '最近解析'},
                   {'type_id': 'help', 'type_name': '使用说明'}]
        if self.market:
            classes.insert(0, {'type_id': 'market', 'type_name': 'BitComet 市场'})
        for ch in self.channels:
            classes.insert(0, {'type_id': 'tg.' + ch, 'type_name': 'TG·' + ch})
        for i, u in enumerate(self.site_urls):
            classes.insert(0, {'type_id': 'site.%d' % i, 'type_name': '资源站%d' % (i + 1)})
        head = [{
            'vod_id': 'help',
            'vod_name': '磁力（BT）播放',
            'vod_pic': '',
            'vod_remarks': '磁力 / 种子',
            'vod_content': '搜索框粘贴 magnet:?... 或 .torrent（本地路径 / file:// / http(s) URL）'
                           '即可边下边播。\n种子会解析出 infoHash 与 tracker 后转磁力，'
                           'mp4/webm 内置直接播；mkv/HEVC 走「磁力外部播放器」。',
        }]
        if self.market:
            status = self.market.status()
            if status.get('state') == 'ready':
                note = '已同步 %d 条 · %s' % (status.get('count', 0),
                                              time.strftime('%m-%d %H:%M',
                                                            time.localtime(status.get('synced_at') or 0)))
            elif status.get('state') == 'stale':
                note = '源不可用 · 保留 %d 条' % status.get('count', 0)
            else:
                note = '尚未同步'
            head.insert(0, {
                'vod_id': 'market.sync', 'vod_name': '同步 BitComet 种子市场', 'vod_pic': '',
                'vod_remarks': note,
                'vod_content': '只读取 BitComet 的市场列表（名称 / 大小 / 分类 / InfoHash），'
                               '不读取下载历史，不启动下载，不改动 BitComet 数据。',
            })
        return {'class': classes, 'filters': {}, 'list': head}

    # ------------------------------------------------------------------ CatVod 分类/搜索
    def _page(self, items, page):
        size = 40
        start = (int(page or 1) - 1) * size
        return {'page': int(page or 1), 'pagecount': max(1, (len(items) + size - 1) // size),
                'limit': size, 'total': len(items), 'list': items[start:start + size]}

    def _link_item(self, it, source):
        magnet = str(it.get('u') or '')
        # 优先用 magnet 里的 dn=（资源名），再退回附近文字 / infoHash
        name = self._name(magnet)
        if name.startswith('磁力 '):
            near = str(it.get('n') or '').strip()
            name = near if near and len(near) > 3 else name
        return {'vod_id': 'm.' + _b64e(magnet),
                'vod_name': name[:80],
                'vod_pic': '', 'vod_remarks': source,
                'vod_content': '磁力链接：\n' + magnet}

    def categoryContent(self, tid, pg, filter, extend):
        tid = str(tid or '')
        page = int(pg or 1)
        items = []
        if tid == 'market':
            if not self.market:
                return self._page([self._info_item('未启用 BitComet 种子市场',
                                                   self.market_error or '在源 ext 里配置本地市场数据库路径后再试。',
                                                   '未配置')], page)
            try:
                result = self._market_query(page=page)
            except Exception:
                return self._page([self._info_item('市场读取失败', '未改动 BitComet 数据；可稍后重试。', '失败')], page)
            status = result['market_status']
            if not result['total']:
                hint = {'ready': '市场里暂时没有条目。',
                        'stale': 'BitComet 源当前不可用，已保留上次成功同步的 %d 条。' % status.get('count', 0),
                        }.get(status.get('state'), status.get('error') or '还没有同步过市场。')
                return self._page([self._info_item('BitComet 种子市场', hint, status.get('state') or '未同步')], page)
            if page > 1:
                return {'page': result['page'], 'pagecount': result['pagecount'], 'limit': result['limit'],
                        'total': result['total'], 'list': result['list']}
            # 第 1 页顶端放分类目录；后续页保持纯列表，翻页不重复塞文件夹。
            head = self._info_item('按分类浏览', '视频 / 音乐 / 图片等，按 BitComet 给的分类筛选。',
                                   '分类', 'market.cats')
            head['vod_tag'] = 'folder'
            return {'page': 1, 'pagecount': result['pagecount'], 'limit': result['limit'],
                    'total': result['total'] + 1, 'list': [head] + result['list']}
        if tid == 'market.cats':
            if not self.market:
                return self._page([], page)
            try:
                counts = self.market.query(page=1)['status']
                cats = self._market_categories()
            except Exception:
                return self._page([self._info_item('分类读取失败', '未改动 BitComet 数据。', '失败')], page)
            if not cats:
                return self._page([self._info_item('BitComet 种子市场', '市场里还没有可分类的条目。',
                                                   str(counts.get('state') or ''))], page)
            rows = []
            for name, count in cats:
                label = self._market_category_label(name)
                item = self._info_item('%s（%d）' % (label, count),
                                       '只看 %s 分类的条目。' % label,
                                       '%d 条' % count, 'market.cat.%s' % name)
                item['vod_tag'] = 'folder'
                rows.append(item)
            return self._page(rows, page)
        if tid.startswith('market.cat.'):
            if not self.market:
                return self._page([], page)
            category = tid[len('market.cat.'):]
            try:
                result = self.market.query(page=page, category=category)
            except Exception:
                return self._page([self._info_item('分类读取失败', '未改动 BitComet 数据。', '失败')], page)
            label = self._market_category_label(category)
            if not result['total']:
                return self._page([self._info_item('%s · 空' % label, '该分类暂无条目。', '0 条')], page)
            return {'page': result['page'], 'pagecount': result['pagecount'], 'limit': result['limit'],
                    'total': result['total'],
                    'list': [self._market_item(row) for row in result['items']]}
        if tid == 'recent':
            recent = [x for x in (self._state.get('recent') or []) if isinstance(x, dict)]
            head = self._info_item('🗑 管理解析记录（单条删除 / 全选）',
                                   '进入后可以单条删除，或一键全选删除全部记录。',
                                   '%d 条' % len(recent), 'recent.manage')
            head['vod_tag'] = 'folder'
            return self._page([head] + self._recent_items(), page)
        if tid == 'recent.manage':
            recent = [x for x in (self._state.get('recent') or []) if isinstance(x, dict)]
            rows = [self._info_item('☑ 全选删除（全部 %d 条）' % len(recent),
                                    '确认后清空「最近解析」的全部记录，不影响已下载的文件。',
                                    '点此确认全部删除', 'recent.del.all')]
            for i, entry in enumerate(recent):
                magnet = str(entry.get('u') or '')
                name = str(entry.get('n') or '') or self._name(magnet)
                rows.append(self._info_item('🗑 删除：' + name[:60],
                                            '磁力链接：%s' % magnet,
                                            '单条删除', 'recent.del.%d' % i))
            return self._page(rows, page)
        if tid.startswith('tg.'):
            for it in self._tg_scan(tid[3:]):
                items.append(self._link_item(it, 'TG·' + tid[3:]))
        elif tid.startswith('site.'):
            idx = int(tid[5:] or 0)
            if 0 <= idx < len(self.site_urls):
                for it in self._site_scan(self.site_urls[idx]):
                    items.append(self._link_item(it, '资源站%d' % (idx + 1)))
        elif tid == 'help':
            return self._page([{'vod_id': 'help', 'vod_name': '磁力（BT）播放', 'vod_pic': '',
                                'vod_remarks': '使用说明', 'vod_content': '搜索框粘贴 magnet 或 .torrent；'
                                '也可在首页进 TG·频道 / 资源站分类。'}], page)
        return self._page(items, page)

    def _name(self, magnet):
        m = _MAGNET_RE.search(magnet)
        if m:
            name = urllib.parse.unquote(m.group(1)).strip()
            if name:
                return name
        m = _BTIH_RE.search(magnet)
        if not m:
            return '磁力链接'
        # 裸磁链没有 dn=：优先用 aria2 落地的 <infohash>.torrent 反查真实片名
        cached = '' if os.environ.get('WINBOX_BT_TOKEN') else _cached_torrent_name(m.group(1))
        if cached:
            return cached
        return '磁力 ' + m.group(1)[:8]

    def searchContent(self, key, quick, pg='1'):
        raw_key = str(key or '').strip()
        key = raw_key
        source = '磁力链接'
        # `bc:` 前缀只搜 BitComet 市场；其余关键词在有市场时一并搜索。
        market_only = raw_key[:3].lower() == 'bc:'
        if market_only:
            keyword = raw_key[3:].strip()
            if not self.market:
                return self._page([self._info_item('未启用 BitComet 种子市场',
                                                   self.market_error or '在源 ext 里配置本地市场数据库路径后再试。',
                                                   '未配置')], pg)
            try:
                result = self._market_query(keyword, page=int(pg or 1))
            except Exception:
                return self._page([self._info_item('市场读取失败', '未改动 BitComet 数据；可稍后重试。', '失败')], pg)
            if not result['total']:
                return self._page([self._info_item('BitComet 市场里没有匹配条目',
                                                   '换个关键词，或先去「同步 BitComet 种子市场」。', '0 条')], pg)
            return {'page': result['page'], 'pagecount': result['pagecount'], 'limit': result['limit'],
                    'total': result['total'], 'list': result['list']}
        if not key.lower().startswith('magnet:'):
            # 本地 .torrent / file:// / http(s) 种子的尾巴
            probe = urllib.parse.urlparse(key).path if re.match(r'^https?://', key, re.I) else key
            if not probe.lower().endswith('.torrent'):
                # 非磁力/种子输入 → 市场（若有）+ 已配置频道/站点一起按关键词过滤。
                # 市场条目有名称和大小，排前面；频道/站点结果保持原样在后。
                # 第 1 页混排；第 2 页起只翻市场，防止市场前 40 条把频道结果挤没。
                page = max(1, int(pg or 1))
                market = None
                if self.market:
                    try:
                        market = self._market_query(raw_key, page=page)
                    except Exception:
                        market = None
                kw = raw_key.lower()
                extra = [x for x in self._all_import_items()
                         if kw in (x['vod_name'] + ' ' + x['vod_content']).lower()]
                if market and market['total']:
                    if page == 1:
                        return self._page(market['list'] + extra, 1)
                    return {'page': market['page'], 'pagecount': market['pagecount'],
                            'limit': market['limit'], 'total': market['total'],
                            'list': market['list']}
                return self._page(extra, pg)
            try:
                raw = _read_torrent(key)
                if os.environ.get('WINBOX_BT_TOKEN'):
                    imported = _app_request('/bt/import', data=raw)
                    if not imported.get('ready') or not imported.get('resource'):
                        raise ValueError(imported.get('error') or '宿主种子导入失败')
                    locator = 'winbox-torrent:' + imported['resource']['reference']
                    name = imported.get('name') or '种子'
                    self._remember(locator, name)
                    return {'list': [{'vod_id': 'm.' + _b64e(locator), 'vod_name': name, 'vod_pic': '', 'vod_remarks': '种子原件·文件清单'}],
                            'page': 1, 'pagecount': 1, 'limit': 1, 'total': 1}
                self._cache_torrent(raw)
                key = _torrent_to_magnet(raw)
                source = '.torrent 种子'
            except Exception as exc:
                return {'list': [self._error_item('种子解析失败：%s' % exc)],
                        'page': 1, 'pagecount': 1, 'limit': 1, 'total': 1}
        item = {'vod_id': 'm.' + _b64e(key),
                'vod_name': self._name(key),
                'vod_pic': '', 'vod_remarks': source,
                'vod_content': '%s：\n%s' % (source, key)}
        self._remember(key, item['vod_name'])
        if key.lower().startswith('magnet:'):
            # 先让客户端把元数据解析任务挂上（不等结果），点进详情时往往已经有文件清单
            # 已有本地种子的不要重复下单：同一 infohash 注册两次会让 aria2 报 12，播放直接失败
            hit = _BTIH_RE.search(key)
            if not (hit and _cached_torrent_path(hit.group(1))):
                _app_resolve(key, 0)
        return {'list': [item], 'page': 1, 'pagecount': 1, 'limit': 1, 'total': 1}

    def _all_import_items(self):
        """搜索时汇总所有已配置频道/站点的磁力条目。"""
        out = []
        for ch in self.channels:
            for it in self._tg_scan(ch):
                out.append(self._link_item(it, 'TG·' + ch))
        for i, url in enumerate(self.site_urls):
            for it in self._site_scan(url):
                out.append(self._link_item(it, '资源站%d' % (i + 1)))
        seen = set()
        uniq = []
        for x in out:
            if x['vod_id'] in seen:
                continue
            seen.add(x['vod_id'])
            uniq.append(x)
        return uniq

    @staticmethod
    def _error_item(message):
        return {'vod_id': 'help', 'vod_name': '种子解析失败', 'vod_pic': '',
                'vod_content': message, 'vod_remarks': '看说明'}

    def detailContent(self, ids):
        vid = ''
        if isinstance(ids, (list, tuple)) and ids:
            vid = str(ids[0] or '')
        elif isinstance(ids, str):
            vid = ids.strip()
            if vid.startswith('['):
                try:
                    arr = json.loads(vid)
                    vid = str(arr[0] or '') if arr else ''
                except Exception:
                    pass
        if vid == 'market.sync':
            if not self.market:
                return {'list': [self._info_item('未启用 BitComet 种子市场',
                                                 self.market_error or '在源 ext 里配置本地市场数据库路径后再试。',
                                                 '未配置')]}
            status = self.market.sync()
            words = {'ready': '已同步 %d 条' % status.get('count', 0),
                     'stale': '同步失败，保留上次 %d 条' % status.get('count', 0),
                     'error': '同步失败，且还没有可用索引',
                     'uninitialized': '同步完成，但没有可用条目'}
            hint = '只读取市场列表；未改动 BitComet 数据，未启动任何下载。'
            if status.get('state') in ('stale', 'error'):
                hint = 'BitComet 可能正在占用或路径已变；旧索引仍可用，可稍后重试。'
            return {'list': [self._info_item('BitComet 种子市场 · ' + words.get(status.get('state'), '已处理'),
                                             hint, status.get('state') or '完成', 'market')]}
        if vid == 'recent.del.all':
            n = self._forget_recent(None)
            return {'list': [self._info_item('已全选删除 %d 条记录' % n,
                                             '「最近解析」列表已清空，已下载的文件不受影响。', '完成')]}
        if vid.startswith('recent.del.'):
            try:
                idx = int(vid.rsplit('.', 1)[-1])
            except Exception:
                idx = -1
            n = self._forget_recent([idx])
            return {'list': [self._info_item('已删除 %d 条记录' % n,
                                             '「最近解析」列表已更新。', '完成')]}
        if vid.startswith('n.'):
            vid = 'm.' + vid[2:]
        if not (isinstance(vid, str) and vid.startswith('m.')):
            return {'list': []}
        magnet = _b64d(vid[2:])
        if os.environ.get('WINBOX_BT_TOKEN'):
            return self._host_detail(vid, magnet)
        name = self._name(magnet)
        self._remember(magnet, name)
        content = '磁力链接：\n' + magnet
        hit = _BTIH_RE.search(magnet)
        files = _cached_torrent_files(hit.group(1)) if hit else []
        if not files and hit:
            # 本地没缓存种子：让客户端先解析（只取元数据，不播放），拿不到就提示解析中
            resolved = _app_resolve(magnet, 1500)
            files = _cached_torrent_files(hit.group(1))
            if not files and resolved and resolved.get('ready'):
                files = resolved.get('files') or []
                if resolved.get('name') and self._is_placeholder_name(name):
                    name = resolved['name']
                    self._remember(magnet, name)
        videos = [(p, n) for p, n in files if _is_video_file(p)] if files else []
        # Legacy/CatVod keeps the generic magnet handoff, not fake per-file IDs.
        play_url = name.replace('$', '＄').replace('#', '＃') + '$' + magnet
        remarks = ('%d 个文件' % len(files)) if files else '磁力资源'
        if len(videos) > 1:
            remarks = '%d 个视频·宿主选片' % len(videos)
        if files:
            total = sum(n for _p, n in files)
            rows = []
            for i, (fp, fn) in enumerate(files[:20], 1):
                rows.append('%2d. %s（%s）' % (i, fp[:70], _humansize(fn)))
            if len(files) > 20:
                rows.append('… 其余 %d 个文件' % (len(files) - 20))
            title = '【已解析】'
            if len(videos) > 1:
                title += '%d 个视频（需宿主选片）/ ' % len(videos)
            content += ('\n\n%s%d 个文件，合计 %s\n%s'
                        % (title, len(files), _humansize(total), '\n'.join(rows)))
        else:
            content += ('\n\n【未解析】本地还没有这个磁链的种子元数据。'
                        '点开播放时才去网络要，冷门种子可能要几十秒甚至超时。')
            content += self._pikpak_index_note(magnet)
        content += ('\n\n提示：当前使用通用磁力协议，未协商精确文件能力；'
                    '多视频需支持选片的宿主处理。WinBox 请升级后从清单选文件，不按集名猜选。')
        return {'list': [{
            'vod_id': vid, 'vod_name': name, 'vod_pic': '',
            'vod_content': content,
            'vod_remarks': remarks,
            'vod_play_from': '磁力',
            'vod_play_url': play_url,
        }]}

    def _pikpak_index_note(self, locator):
        """PikPak 内容索引只读快览：秒出清单，不写网盘、不占空间；播放仍走 BT。"""
        if str(self.ext.get('pikpak_index', '1')).strip().lower() in ('0', 'false', 'no', 'off'):
            return ''
        token, proxy = _pikpak_index_credentials(self.ext)
        if not token:
            return ''
        try:
            hit = _pikpak_index_resolve(locator, token, proxy, timeout=4.0)
        except Exception:
            return ''
        if not hit:
            return ''
        rows = hit['files']
        videos = [f for f in rows if _is_video_file(f['path'])]
        lines = ['\n\n【PikPak 内容索引快览】%d 个文件（%d 个视频），仅读取目录元数据，不占用网盘空间。'
                 % (len(rows), len(videos))]
        for item in rows[:20]:
            lines.append('%2d. %s（%s）' % (len(lines) - 1, item['path'][:70], _humansize(item['size'])))
        if len(rows) > 20:
            lines.append('… 其余 %d 个文件' % (len(rows) - 20))
        if hit.get('truncated'):
            lines.append('注意：索引分页未读完，清单可能不完整。')
        lines.append('播放仍由本机 BT 引擎取流；若需秒存播放，请在「PikPak 网盘」源搜索同一磁力。')
        return '\n'.join(lines)

    def _host_detail(self, vid, locator):
        caps = _app_capabilities()
        if caps.get('version') != 1 or not caps.get('exactFile'):
            return {'list': [self._info_item('宿主需要升级', '当前宿主不支持精确选片；可复制原链接，不能按集猜文件。', '不支持')]}
        imported = locator.startswith('winbox-torrent:')
        resolved = (_app_request('/bt/resolve', {'reference': locator[len('winbox-torrent:'):]})
                    if imported else _app_resolve(locator, 1500))
        resource = resolved.get('resource') or {'kind': 'magnet', 'uri': locator, 'infoHash': resolved.get('infoHash')}
        files = resolved.get('files') or []
        videos = [f for f in files if isinstance(f, dict) and f.get('index') and
                  _is_video_file(f.get('path')) and int(f.get('length') or 0) > 0]
        videos.sort(key=lambda f: _natural_key(f['path']))
        episodes = []
        for f in videos[:200]:
            intent = {'version': 1, 'resource': resource,
                      'file': {'index': f['index'], 'path': f['path'], 'length': f['length']}, 'action': 'play'}
            label = (_stem(f['path']) or '视频').replace('$', '＄').replace('#', '＃')
            episodes.append(label + '$bt1.' + _b64e(json.dumps(intent, ensure_ascii=False, separators=(',', ':'))))
        name = resolved.get('name') or self._name(locator)
        if resolved.get('ready'):
            note = '已解析 %d 个文件，按原始文件编号选片；不按大小猜集。' % len(files)
        else:
            note = {'pending': '元数据解析中，请稍后重新打开详情。', 'unsupported': '宿主不支持此资源。'}.get(
                resolved.get('status'), resolved.get('error') or '元数据尚未就绪，可重试。')
            note += self._pikpak_index_note(locator)
        return {'list': [{'vod_id': vid, 'vod_name': name, 'vod_pic': '', 'vod_content': note,
                          'vod_remarks': '%d 个视频' % len(videos) if videos else note,
                          'vod_play_from': '磁力' if episodes else '', 'vod_play_url': '#'.join(episodes)}]}

    def playerContent(self, flag, id, vipFlags):
        vid = str(id or '')
        if vid.startswith('bt1.'):
            try:
                intent = json.loads(_b64d(vid[4:]))
                if intent.get('version') != 1 or intent.get('action') != 'play':
                    raise ValueError('unsupported BT intent')
                return {'parse': 0, 'playUrl': '', 'url': '', 'bt': intent, 'header': {}}
            except Exception:
                return {'parse': 1, 'url': '', 'message': '文件身份无效，请重新打开清单'}
        magnet = _b64d(vid[2:]) if vid.startswith('m.') else vid
        return {'parse': 0, 'playUrl': '', 'url': magnet, 'header': {}}
