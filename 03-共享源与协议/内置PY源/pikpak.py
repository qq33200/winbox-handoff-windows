# -*- coding: utf-8 -*-
# 本文件只提供通用技术实现：造铲子，不评判用它挖什么。不因名称、标题、描述等文字信息判定内容或用途；用途与判断权归使用者。
"""
PikPak 网盘源（Win-Box / CatVod type=3 Python 源）

设计目标：对齐 uz影视 的 panTools-PikPak 能力，但不依赖 uz 运行时：
  * 粘贴 PikPak 分享链接（mypikpak.com/s/... 或 pikpak.me/s/...）直接解析播放
  * 支持 PikPak 账号 Token：浏览「我的网盘」、取原画直链、公共模式失败时转存兜底
  * 支持按 TG 公开频道扫描 PikPak 分享链接（可选，需能访问 t.me）
  * 独立「Google 搜索」分类使用公开搜索组件，免 Key，结果可直接进入分享目录
  * 支持 HTTP 代理（PikPak 分享接口对大陆 IP 返回 PROHIBITED，实测必须走代理）

配置写在源的 ext（JSON）里，或同目录的 pikpak-config.json（优先级更高）：
{
  "proxy": "http://127.0.0.1:7890",
  "token": "Bearer eyJhbGciOi...",
  "channels": ["some_channel"],
  "use_token_restore": false
}

只使用标准库，方便在 Win-Box 自带 CPython 与本机 Python 上直接跑。

本文件只提供通用技术实现：造铲子，不评判用它挖什么。
不因名称、标题、描述等文字信息判定内容或用途；用途与判断权归使用者。
"""

import base64
import copy
import datetime
import gzip
import http.cookiejar
import json
import os
import re
import shutil
import socket
import ssl
import sys
import tempfile
import threading
import time
import urllib.error
import xml.etree.ElementTree as ET
import zipfile
import urllib.parse
import urllib.request
import hashlib
import builtins
from contextlib import contextmanager
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, as_completed, wait
from html.parser import HTMLParser

# Expose the builtin for compatibility with hosts/tests that inspect the
# loaded single-file source module directly (and keep all internal file I/O
# using the ordinary builtin implementation).
open = builtins.open

_ANDROID = (sys.platform.startswith('linux') and
            (os.path.exists('/system/build.prop') or
             bool(os.environ.get('ANDROID_ROOT'))))
MOBILE = (os.name != 'nt') or _ANDROID or bool(os.environ.get('PIKPAK_MOBILE'))


def _bool_setting(value, default=False):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        value = value.strip().lower()
        if value in ('true', '1', 'yes', 'on'):
            return True
        if value in ('false', '0', 'no', 'off', ''):
            return False
    return bool(default)


def _img_url(link):
    """电脑上走 Win-Box 本机 /img 中继；手机上直接用 PikPak 缩略图地址。"""
    link = str(link or '')
    if not link:
        return ''
    if MOBILE:
        return link
    return 'http://127.0.0.1:9978/img?u=' + urllib.parse.quote(link, safe='')


# ---- 懒人包：自动找代理，不需要单独配置文件 ----
_AUTO_PROXY_CACHE = None


def _app_proxy_candidates():
    """从 App 的 TV/proxy.json 里挖代理地址（配置里写的是 file://TV/proxy.json）。"""
    found = []
    paths = []
    for env_name in ('EXTERNAL_STORAGE', 'TVBOX_HOME'):
        v = str(os.environ.get(env_name) or '').strip()
        if v:
            paths.append(v if v.endswith('.json') else os.path.join(v, 'TV', 'proxy.json'))
    paths += [
        '/sdcard/TV/proxy.json',
        '/storage/emulated/0/TV/proxy.json',
        '/sdcard/tvbox/TV/proxy.json',
        '/storage/emulated/0/tvbox/TV/proxy.json',
    ]
    for path in paths:
        try:
            text = open(path, encoding='utf-8', errors='ignore').read()
        except Exception:
            continue
        import re as _re
        for m in _re.findall(r'https?://[^\s"\'<>]+', text):
            u = m.rstrip('\\,;]}\'')
            if u.endswith('.json'):
                continue
            if u not in found:
                found.append(u)
    return found


def _probe_proxy(proxy):
    """探测某个代理能不能让 PikPak 接口正常返回（非地区拦截）。"""
    try:
        handlers = [urllib.request.ProxyHandler({})]
        if proxy:
            handlers = [urllib.request.ProxyHandler({'http': proxy, 'https': proxy})]
        opener = urllib.request.build_opener(*handlers)
        req = urllib.request.Request(
            'https://api-drive.mypikpak.com/drive/v1/files?limit=1',
            headers={'User-Agent': 'Mozilla/5.0'},
        )
        with opener.open(req, timeout=1.5) as resp:
            body = resp.read(2048).decode('utf-8', 'ignore')
        if 'PROHIBITED' in body.upper() or '当前地区不可用' in body:
            return False
        return True
    except urllib.error.HTTPError:
        return True   # 401/403 说明网络通了
    except Exception:
        return False


def _auto_proxy():
    global _AUTO_PROXY_CACHE
    if _AUTO_PROXY_CACHE is not None:
        return _AUTO_PROXY_CACHE
    # 落盘缓存：影视壳每次调用可能是新进程，避免每次都探测 6 个候选
    cache_file = os.path.join(tempfile.gettempdir(), 'pikpak-auto-proxy.json')
    try:
        if os.path.isfile(cache_file):
            obj = json.load(open(cache_file, encoding='utf-8'))
            if obj.get('t', 0) + 6 * 3600 > time.time():
                _AUTO_PROXY_CACHE = str(obj.get('p') or '')
                return _AUTO_PROXY_CACHE
    except Exception:
        pass
    candidates = []
    # 1) 内置代理（懒人包默认留空，高级用户可自己改这里）
    embedded = ''
    if embedded:
        candidates.append(embedded)
    # 2) App 自己的代理配置：只有一条时直接信任（影视壳搜索有超时，不能慢慢探）
    app_proxies = _app_proxy_candidates()
    if len(app_proxies) == 1:
        _AUTO_PROXY_CACHE = app_proxies[0]
        try:
            json.dump({'p': _AUTO_PROXY_CACHE, 't': time.time()},
                      open(cache_file, 'w', encoding='utf-8'))
        except Exception:
            pass
        print('[pikpak] 使用 App 代理：%s' % _AUTO_PROXY_CACHE)
        return _AUTO_PROXY_CACHE
    for x in app_proxies:
        if x not in candidates:
            candidates.append(x)
    # 3) 手机上常见本地代理端口
    for port in (7890, 10809, 1080, 8888, 8080, 7897):
        u = 'http://127.0.0.1:%d' % port
        if u not in candidates:
            candidates.append(u)
    # 4) 直连（手机全局 VPN 时可直接用）
    if '' not in candidates:
        candidates.append('')
    picked = ''
    for c in candidates:
        if _probe_proxy(c):
            picked = c
            break
    _AUTO_PROXY_CACHE = picked
    try:
        json.dump({'p': picked, 't': time.time()}, open(cache_file, 'w', encoding='utf-8'))
    except Exception:
        pass
    print('[pikpak] 自动代理：%s' % (picked or '直连'))
    return picked

def _normalize_share_link(link):
    """把各种协议/域名/子域的分享链接统一成 https://mypikpak.com/s/<sid>[/<folder>][?pwd=...]。"""
    text = str(link or '').strip()
    match = _SHARE_ID_RE.search(text)
    if not match:
        return text
    sid, folder = match.group(1), (match.group(2) or '')
    url = 'https://mypikpak.com/s/' + sid + (('/' + folder) if folder else '')
    pwd = re.search(r'[?&](?:pwd|pass_code|passcode|code)=([^&\s]+)', text, re.I)
    if pwd:
        url += '?pwd=' + urllib.parse.quote(urllib.parse.unquote(pwd.group(1)))
    return url


# 已确认失效的链接内目录 ID：命中后直接回退根目录，省掉一次必失败的 detail 请求
_BAD_FOLDER_IDS = {}

def _trace(tag):
    try:
        path = os.path.join(tempfile.gettempdir(), 'pikpak-trace.log')
        with open(path, 'a', encoding='utf-8') as fh:
            fh.write('%s %s\n' % (time.strftime('%H:%M:%S'), tag))
    except Exception:
        pass


UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36')
# PikPak 分享链接的多种协议/域名写法（http(s)、pikpak://、mypikpak://、www/m 子域）
_SHARE_LINK_RE = (r'(?:(?:https?|pikpak|mypikpak)://)?'
                  r'(?:(?:www\.|m\.)?(?:mypikpak\.com|mypikpak\.net|pikpak\.me|pikpak\.com)/)?'
                  r's/[A-Za-z0-9_/-]+(?:\?[A-Za-z0-9_=&%-]+)?')
_SHARE_ID_RE = re.compile(
    r'(?:(?:https?|pikpak|mypikpak)://)?'
    r'(?:(?:www\.|m\.)?(?:mypikpak\.com|mypikpak\.net|pikpak\.me|pikpak\.com)/)?'
    r's/([A-Za-z0-9_-]+)(?:/([A-Za-z0-9_-]+))?', re.I)
_CSV_PAGE_SIZE = 12
# 分享首图缓存：命中结果保留 6 小时；确认无图保留 1 小时，避免反复扫空分享。
_SHARE_COVER_TTL = 6 * 3600
_SHARE_COVER_EMPTY_TTL = 3600
_SHARE_TITLE_TTL = 6 * 3600
# TG 一页最多交付 30 条，避免单个超长链接帖（几百条）让命名/封面查询挤在同一请求里。
_TG_PAGE_MAX = 30
_TG_PREFETCH_COVER_BUDGET = 12.0

_MAGNET_BTIH_RE = re.compile(
    r'^magnet:\?[^#\s]*?xt=urn:btih:([0-9a-fA-F]{40}|[A-Za-z2-7]{32})(?:[&#\s]|$)', re.I)


def _magnet_info_hash(text):
    """只从 magnet:? 链接提取 btih，统一成 40 位小写 hex；无效返回空串。"""
    match = _MAGNET_BTIH_RE.search(str(text or '').strip())
    if not match:
        return ''
    raw = match.group(1)
    if len(raw) == 40:
        return raw.lower()
    try:
        return base64.b32decode(raw.upper()).hex()
    except Exception:
        return ''


_TG_URL_RE = re.compile(r'^(?:https?://)?(?:t\.me|telegram\.me)/(?:s/)?([A-Za-z0-9_]{4,32})/?$', re.I)
_TG_AT_RE = re.compile(r'^@([A-Za-z0-9_]{4,32})$')
_TG_PREFIX_RE = re.compile(r'^tg[:：]\s*([A-Za-z0-9_]{4,32})$', re.I)


def _chrome_profile_dirs():
    """只读列出 Chrome 全部 Profile，按 Local Storage 最近活跃排序。"""
    base = os.environ.get('LOCALAPPDATA') or ''
    root = os.path.join(base, 'Google', 'Chrome', 'User Data')
    if not os.path.isdir(root):
        return []
    try:
        names = os.listdir(root)
    except Exception:
        return []
    out = []
    for name in names:
        if name != 'Default' and not name.startswith('Profile '):
            continue
        profile = os.path.join(root, name)
        leveldb = os.path.join(profile, 'Local Storage', 'leveldb')
        if not os.path.isdir(leveldb):
            continue
        try:
            mtime = max(
                os.path.getmtime(os.path.join(leveldb, f))
                for f in os.listdir(leveldb)
                if f != 'LOCK' and os.path.isfile(os.path.join(leveldb, f)))
        except Exception:
            mtime = 0
        out.append((mtime, profile))
    out.sort(reverse=True)
    return [path for _mtime, path in out]


def _chrome_leveldb_blobs(profile_dir=''):
    """只读复制 Chrome leveldb 文件，产出含 mypikpak 的原始字节；跳过 LOCK。"""
    profiles = [profile_dir] if profile_dir else _chrome_profile_dirs()
    with tempfile.TemporaryDirectory(prefix='pikpak-chrome-ro-') as tmp:
        for profile in profiles:
            leveldb = os.path.join(profile, 'Local Storage', 'leveldb')
            if not os.path.isdir(leveldb):
                continue
            try:
                names = sorted(os.listdir(leveldb))
            except Exception:
                continue
            for name in names:
                src = os.path.join(leveldb, name)
                if name == 'LOCK' or not os.path.isfile(src):
                    continue
                try:
                    shutil.copyfile(src, os.path.join(tmp, name))
                    with open(os.path.join(tmp, name), 'rb') as fh:
                        raw = fh.read()
                except Exception:
                    continue
                if b'mypikpak' in raw.lower():
                    yield raw


def _chrome_pikpak_jwts(profile_dir='', now=None):
    """只读提取 Chrome 中 mypikpak.com 的未过期 JWT；不写任何文件。"""
    pat = re.compile(rb'eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}')
    pat16 = re.compile(r'eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}')
    found = set()
    for raw in _chrome_leveldb_blobs(profile_dir):
        for match in pat.finditer(raw):
            found.add(match.group(0).decode('ascii'))
        text16 = raw.decode('utf-16-le', 'ignore')
        if 'mypikpak' in text16.lower():
            for match in pat16.finditer(text16):
                found.add(match.group(0))
    now = now if now is not None else time.time()
    pad = lambda s: s + '=' * (-len(s) % 4)
    ranked = []
    for tok in found:
        try:
            payload = json.loads(base64.urlsafe_b64decode(pad(tok.split('.')[1])))
            exp = payload.get('exp') or 0
            if exp > now:
                ranked.append((exp, tok))
        except Exception:
            continue
    ranked.sort(reverse=True)
    return [tok for _exp, tok in ranked]


_CREDENTIALS_KEY_RE = re.compile(rb'credentials_([A-Za-z0-9_-]{6,64})')
_CREDENTIALS_JSON_RE = re.compile(rb'\{[^{}]{0,2000}"refresh_token"[^{}]{0,2000}\}')


def _chrome_pikpak_credentials(profile_dir=''):
    """只读提取 Chrome 网页会话 credentials_* 中的长效刷新凭据；不写任何文件。"""
    out = []
    seen = set()
    decoder = json.JSONDecoder()
    for raw in _chrome_leveldb_blobs(profile_dir):
        sources = [raw]
        text16 = raw.decode('utf-16-le', 'ignore')
        if text16:
            sources.append(text16.encode('utf-8', 'ignore'))
        for blob in sources:
            for cm in _CREDENTIALS_KEY_RE.finditer(blob):
                tail = blob[cm.end():cm.end() + 2600]
                for jm in _CREDENTIALS_JSON_RE.finditer(tail):
                    try:
                        obj, _end = decoder.raw_decode(jm.group(0).decode('utf-8', 'ignore'))
                    except Exception:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    refresh = str(obj.get('refresh_token') or '').strip()
                    if not refresh or refresh in seen:
                        continue
                    seen.add(refresh)
                    out.append({
                        'client_id': cm.group(1).decode('ascii'),
                        'refresh_token': refresh,
                        'access_token': str(obj.get('access_token') or '').strip(),
                        'expires_at': str(obj.get('expires_at') or ''),
                    })
    out.sort(key=lambda c: c['expires_at'], reverse=True)
    return out


def _parse_tg_channel(text):
    """把 t.me/xxx、@xxx、tg:xxx 统一成频道名；不是频道输入时返回空串。"""
    t = str(text or '').strip()
    for rx in (_TG_URL_RE, _TG_AT_RE, _TG_PREFIX_RE):
        m = rx.match(t)
        if m:
            return m.group(1)
    return ''


_TG_WEB_URL = re.compile(r'https?://[A-Za-z0-9._~:/?\#\[\]@!$&()*+,;=%-]+', re.I)
_TG_SHARE_PATH = re.compile(r'/s/([A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)?)/?', re.I)
_TG_SHARE_HOSTS = {'mypikpak.com', 'mypikpak.net', 'pikpak.me', 'pikpak.com'}


def _tg_share_url(href):
    """从实际链接或 Telegram Instant View 中取分享；原样保留 query。"""
    try:
        link = urllib.parse.urlsplit(href.strip())
        if link.scheme in ('http', 'https') and link.netloc.lower() in ('t.me', 'telegram.me') and link.path == '/iv':
            link = urllib.parse.urlsplit(urllib.parse.parse_qs(link.query).get('url', [''])[0])
        host = link.netloc.lower()
        if host.startswith(('www.', 'm.')):
            host = host.split('.', 1)[1]
        path = _TG_SHARE_PATH.fullmatch(link.path)
        if link.scheme in ('http', 'https') and host in _TG_SHARE_HOSTS and path:
            return urllib.parse.urlunsplit(('https', 'mypikpak.com', '/s/' + path[1], link.query, ''))
    except ValueError:
        pass
    return ''

_TITLE_GENERIC = frozenset((
    '', '-', '--', 'ibb', 'drive', 'pikpak', 'pikpak drive', 'pikpak 云盘', 'pikpak 网盘',
    'pikpak 分享', 'pikpak share', '云盘', '网盘', '分享', '资源', '文件', '文件夹',
    '视频', '图片', '音乐', '推荐', '影视', '抖音', '妙招', '小技巧', '信息', '档案',
    '点击下载', '点此下载', '立即下载', '下载', '打开', '保存', '查看', '复制链接',
    '未命名', '未命名分享', '无标题', '首页', '首页推荐', '最新', '合集', '目录',
    'sample', 'video', 'file', 'folder', 'share', 'shared', 'download', 'open',
))

_TITLE_HEADER_GROUPS = (
    ('文件名', '文件名称', '文件名/标题', 'filename', 'file name', 'name'),
    ('资源名', '资源名称', '片名', '标题', '名称', 'title', 'resource', 'resource name', '资源'),
)

_TITLE_META_RX = re.compile(
    r'(?i)(?:文件名|文件名称|资源名|资源名称|片名|标题|名称|filename|file\s*name|name|title)\s*[:：]\s*(.+)')
_TITLE_CUT_RX = re.compile(
    r'(?i)(?:\s+is\s+shared\s+on\s+pikpak\b|[|｜•]|(?:链接|大小|时长|文件数|预览图|标签|备注|提取码|密码)\s*[:：])')


def _is_generic_title(value, sid=''):
    """Reject shell captions, share IDs and obvious placeholders."""
    low = str(value or '').strip().lower().strip(' \t-—|｜:：,，。;；')
    if not low:
        return True
    if not re.search(r'[0-9a-z\u4e00-\u9fff]', low):
        return True
    if low in _TITLE_GENERIC:
        return True
    if sid and low in (str(sid).lower(), str(sid)[:8].lower()):
        return True
    if re.fullmatch(r'(?i)(?:pik\s*pak(?:\s*drive)?|pikpak\s*(?:云盘|网盘|分享)?|drive)\s*(?:分享|资源|文件)?', low):
        return True
    if re.fullmatch(r'(?i)(?:pik\s*pak\s*)?分享\s*[:：]?\s*[a-z0-9_-]{4,32}', low):
        return True
    if re.fullmatch(r'(?i)tg\s*分享\s*[a-z0-9_-]{4,32}', low):
        return True
    if re.fullmatch(r'(?i)(?:编号|no\.?|id|序)\s*[:：]?\s*\d+', low):
        return True
    if re.fullmatch(r'\d+', low):
        return True
    if re.fullmatch(r'(?i)(?:复制|打开|点击|下载|保存|查看|领取|分享).{0,12}(?:链接|文件|app|网盘)', low):
        return True
    if sum(token in low for token in ('复制', '打开', '保存', '链接', '下载')) >= 2 and (
            'pikpak' in low or 'app' in low or '文件' in low):
        return True
    return False


def _title_score(value, sid=''):
    name = _clean_title(value, sid)
    if not name:
        return -1000
    score = min(len(name), 80) / 4.0
    if re.search(r'\.[A-Za-z0-9]{2,5}$', name):
        score += 24
    if re.search(r'[\u4e00-\u9fff]', name):
        score += 8
    if re.search(r'(?i)(?:链接|大小|复制|打开|保存|分享|文件数|预览图)', name):
        score -= 28
    if len(name) > 100:
        score -= 16
    return score


def _better_title(left, right, sid=''):
    a, b = _clean_title(left, sid), _clean_title(right, sid)
    if not a:
        return b
    if not b:
        return a
    return a if _title_score(a, sid) >= _title_score(b, sid) else b


def _clean_title(value, sid=''):
    """Extract a usable resource name from captions, relay fields and old cache rows."""
    text = str(value or '').replace('\ufeff', '').strip()
    if not text:
        return ''
    text = _TG_WEB_URL.sub(' ', text)
    text = ' '.join(text.split())
    text = _TG_CODE_TEXT_RE.sub(' ', text).strip()
    if not text:
        return ''
    if re.match(r'(?i)^\s*pikpak\s+drive\s+shared\s+by\b', text):
        return ''
    if re.fullmatch(r'(?i)\s*pik\s*pak\s*分享\s*[:：]?\s*[A-Za-z0-9_-]{4,32}\s*', text):
        return ''
    shared = re.match(r'(?i)^\s*pikpak\s+drive\s+(.+?)\s+is\s+shared\s+on\s+pikpak\b', text)
    if shared:
        text = shared.group(1)
    meta = _TITLE_META_RX.search(text)
    if meta:
        text = meta.group(1)
    text = _TITLE_CUT_RX.split(text, 1)[0]
    text = re.sub(
        r'(?i)^\s*pik\s*pak\s*(?:drive\s*)?(?:网盘|云盘|分享|资源|文件夹)?\s*[:：]?\s*', '', text)
    text = re.sub(
        r'(?i)^\s*(?:文件名|资源名|资源名称|片名|标题|名称|name|filename|file\s*name|title)\s*[:：]\s*', '', text)
    text = text.strip(' \t\r\n-—|｜:：,，。;；')
    if _is_generic_title(text, sid):
        return ''
    return text[:120].rstrip()


_tg_title = _clean_title


def _header_rank(value):
    key = re.sub(r'[\s_\-]', '', str(value or '').strip().lower())
    for rank, group in enumerate(_TITLE_HEADER_GROUPS):
        for alias in group:
            if key == re.sub(r'[\s_\-]', '', alias.lower()):
                return rank
    return -1


def _pick_table_title(headers, cells):
    """Prefer explicit name columns; never let a long remark outrank the title."""
    values = [str(x or '').strip().strip('"') for x in cells]
    if headers:
        for rank in range(len(_TITLE_HEADER_GROUPS)):
            for idx, header in enumerate(headers):
                if _header_rank(header) != rank or idx >= len(values):
                    continue
                candidate = _clean_title(values[idx])
                if candidate:
                    return candidate
    scored = [(_title_score(value), value) for value in values
              if value and not re.search(_SHARE_LINK_RE, value, re.I)]
    if not scored:
        return ''
    return _clean_title(max(scored, key=lambda pair: pair[0])[1])


def _parse_table_lines(lines):
    """Shared row reader for CSV/TXT and the standard-library xlsx line export."""
    import csv as _csv
    import io as _io
    rows = []
    for line in lines:
        raw_line = str(line or '').strip()
        if not raw_line:
            continue
        if '\t' in raw_line:
            parts = raw_line.split('\t')
        else:
            try:
                parts = next(_csv.reader(_io.StringIO(raw_line)), [])
            except Exception:
                parts = re.split(r'[,;]', raw_line)
            if len(parts) <= 1 and ';' in raw_line:
                parts = raw_line.split(';')
        rows.append([str(x or '').strip().strip('"') for x in parts])
    header, start = [], 0
    for idx, row in enumerate(rows[:5]):
        if any(_header_rank(cell) >= 0 for cell in row) and any(
                re.search(_SHARE_LINK_RE, cell, re.I) for cell in row):
            header, start = row, idx + 1
            break
    out, seen = [], set()
    for row in rows[start:]:
        url = ''
        for cell in row:
            found = re.search(_SHARE_LINK_RE, cell, re.I)
            if found:
                url = found.group(0).rstrip('.,;)!?')
                if not re.match(r'(?i)^(?:https?|pikpak|mypikpak)://', url):
                    url = 'https://' + url
                break
        if not url or url in seen:
            continue
        seen.add(url)
        name = _pick_table_title(header, row)
        if name:
            out.append({'u': url, 'n': name})
    return out


_TG_POST_CODE_RE = re.compile(
    r'(?:提取码|访问码|密码|pass\s*code|passcode|pwd)(?:\s*[:：=]\s*|\s+)([A-Za-z0-9]{4,12})', re.I)


def _tg_with_code(url, text):
    """把帖子正文里的提取码/密码挂到分享链接上，供标题与封面查询使用。"""
    raw = str(url or '')
    if not raw or re.search(r'[?&](?:pwd|pass_code|passcode|code)=', raw, re.I):
        return raw
    found = _TG_POST_CODE_RE.search(str(text or ''))
    if not found:
        return raw
    return raw + ('&' if '?' in raw else '?') + 'pwd=' + urllib.parse.quote(found.group(1))


_TG_CODE_TEXT_RE = re.compile(
    r'\s*(?:提取码|访问码|密码|pass\s*code|passcode|pwd)(?:\s*[:：=]\s*|\s+)[A-Za-z0-9]{4,12}\s*', re.I)


def _tg_fallback_title(url):
    """Give every TG share a deterministic non-placeholder title."""
    match = _SHARE_ID_RE.search(str(url or ''))
    sid = match.group(1) if match else ''
    return 'TG分享 ' + (sid[:12] if sid else '资源')


def _tg_local_titles(text, count, cleaner, used=()):
    """Pair one title line with each otherwise-unlabelled link, conservatively."""
    if count <= 0:
        return []
    known = {str(value or '').strip() for value in used if str(value or '').strip()}
    raw = ''.join(text or '') if isinstance(text, (list, tuple)) else str(text or '')
    candidates = []
    for line in raw.splitlines():
        try:
            value = cleaner(line)
        except Exception:
            value = ''
        value = str(value or '').strip()
        if re.search(r'(?:点击|点此|点我|立即|前往|查看|打开|下载|获取|保存|提取|链接)\s*[!！。,.，:：]?$', value, re.I):
            continue
        if value and value not in known and value not in candidates:
            candidates.append(value)
    if len(candidates) == count:
        return candidates
    media = [value for value in candidates
             if re.search(r'\.[A-Za-z0-9]{2,5}$', value)]
    return media if len(media) == count else []


class _TgPosts(HTMLParser):
    """读帖子本身的链接、文案和缩略图，不把作者/日期等界面文字当文件名。"""
    def __init__(self):
        super().__init__()
        self.posts = []
        self._depth = self._post_at = self._text_at = 0
        self._label = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = (attrs.get('class') or '').split()
        if tag == 'div':
            self._depth += 1
            if not self._post_at and 'tgme_widget_message_wrap' in classes:
                self._post_at = self._depth
                self.posts.append({'links': [], 'text': [], 'pic': '', 'time': ''})
            if self._post_at and 'tgme_widget_message_text' in classes:
                self._text_at = self._depth
        if not self._post_at:
            return
        post = self.posts[-1]
        if tag == 'a':
            url = _tg_share_url(attrs.get('href') or '')
            self._label = [] if url else None
            if url:
                post['links'].append((url, self._label))
        elif tag == 'br' and self._text_at:
            self.handle_data('\n')
        elif tag == 'time' and not post['time']:
            post['time'] = attrs.get('datetime') or ''
        if not post['pic'] and 'tgme_widget_message_photo_wrap' in classes:
            photo = re.search(r"background-image:\s*url\(['\"]?([^'\")]+)", attrs.get('style') or '')
            if photo:
                post['pic'] = photo[1]

    def handle_endtag(self, tag):
        if tag == 'a':
            self._label = None
        if tag == 'div':
            if self._depth == self._text_at:
                self._text_at = 0
            if self._depth == self._post_at:
                self._post_at = 0
                self._label = None
            self._depth = max(0, self._depth - 1)

    def handle_data(self, data):
        if self._label is not None:
            self._label.append(data)
        if self._text_at:
            post = self.posts[-1]
            post['text'].append(data)
            if self._label is None:
                for match in _TG_WEB_URL.finditer(data):
                    url = _tg_share_url(match[0].rstrip('.,;)!?'))
                    if url:
                        post['links'].append((url, []))


class _TgPrevLinks(HTMLParser):
    """只从公开预览的较早消息导航收集游标候选，不跟随 HTML 中任意 URL。"""
    def __init__(self):
        super().__init__()
        self.hrefs = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        rel = (attrs.get('rel') or '').lower().split()
        classes = (attrs.get('class') or '').split()
        if ((tag in ('link', 'a') and 'prev' in rel)
                or (tag == 'a' and 'tme_messages_more' in classes)):
            if attrs.get('href'):
                self.hrefs.append(attrs['href'])


def _tg_older_cursor(text, channel, before):
    parser = _TgPrevLinks()
    parser.feed(text)
    base = 'https://t.me/s/' + urllib.parse.quote(channel, safe='')
    for href in parser.hrefs:
        try:
            url = urllib.parse.urlsplit(urllib.parse.urljoin(base, href))
            if (url.scheme != 'https' or url.netloc.lower() not in ('t.me', 'telegram.me')
                    or urllib.parse.unquote(url.path).rstrip('/').lower() != ('/s/' + channel).lower()):
                continue
            cursor = urllib.parse.parse_qs(url.query).get('before', [''])[0]
            if re.fullmatch(r'[1-9][0-9]{0,19}', cursor) and (not before or int(cursor) < int(before)):
                return cursor
        except ValueError:
            continue
    return ''


API_BASE = 'https://api-drive.mypikpak.com'
USER_BASE = 'https://user.mypikpak.com'
CLIENT_ID = 'YUMx5nI8ZU8Ap8pm'
DEVICE_ID = '9e8c121ebc0b409e85cc72cb2d424b54'
CAPTCHA_SIGN = '1.00d38b84b3231b2ac78b41091c11e5ca'

VIDEO_EXT = {
    '.mp4', '.mkv', '.avi', '.mov', '.wmv', '.flv', '.webm', '.m4v', '.ts',
    '.m2ts', '.mpg', '.mpeg', '.rmvb', '.rm', '.3gp', '.ogv', '.vob',
}

IMAGE_EXT = {
    '.jpg', '.jpeg', '.png', '.gif', '.webp', '.bmp', '.avif', '.svg', '.ico',
    '.heic', '.heif', '.tif', '.tiff', '.jfif', '.pjpeg', '.apng',
}

HELP_TEXT = """PikPak 网盘源 · 使用说明

一、直接播分享链接
在 Win-Box 顶部搜索框里粘贴 PikPak 分享链接（https://mypikpak.com/s/xxxx），
点搜索 → 打开结果 → 就能看到分享里的视频列表。

二、大陆网络必须配代理
PikPak 的分享接口对大陆 IP 返回「分享功能在当前地区不可用」。
到「配置 → 源 → 编辑该源 → ext」里填：
  {"proxy":"http://127.0.0.1:7890"}
（端口换成你自己的 HTTP 代理；只支持 http 代理，不支持 socks5）

三、看自己的网盘
浏览器登录 mypikpak.com → F12 → Network → 任意 api-drive.mypikpak.com 请求
→ 复制请求头里的 authorization 整条（以 Bearer 开头）→ 填到 ext：
  {"token":"Bearer eyJhbGciOi..."}
保存后首页会出现「我的网盘」分类。

四、磁力秒存（需 Token）
在搜索框粘贴 magnet:?xt=urn:btih:... 链接，会查询 PikPak 内容索引；
点开索引里的视频后，按 GCID 零传输链入你的网盘，再走原有网盘直链播放。
只有被点开的文件会写入网盘，重复点击复用缓存；若内容未被 PikPak 收录，
会提示改用「磁力（BT）播放」源。秒存会占用网盘空间及上传额度。

五、大文件
公共模式拿不到原画时，可把 use_token_restore 设为 true：
  {"token":"Bearer ...","use_token_restore":true}
它会先把文件转存到你的网盘再取直链（会占用网盘空间）。

六、TG 频道扫描（可选）
  方式一：直接进首页「TG 频道」→「➕ 添加 TG 频道」，到搜索框粘贴 t.me/xxx 或 @xxx；
  方式二：在 ext 里写 {"channels":["频道username1","频道username2"]}
首页「TG 频道」里会列出这些频道；搜索关键词时也会在频道里找。
普通关键词也会同时检索已导入 CSV 资源。
仅支持公开频道，且本机要能访问 t.me。

七、Google 免 Key 搜索
在分类栏点击「Google 搜索」，在该页面的专用输入框搜索，无需 Key、扩展或浏览器辅助。
顶部原搜索框保留分享链接解析、TG 和本人网盘搜索，不请求 Google。
Google 若要求 JavaScript/验证，显示原因；可手动复制分享链接粘贴到搜索框解析。
浏览器验证状态不会自动同步到 PY。
仅搜索公开分享；搜索命中不代表分享仍有效。可在 ext 设置 google_search=false 关闭。
"""


class PikPakError(Exception):
    pass


class RegionBlocked(PikPakError):
    pass


class AuthRequired(PikPakError):
    pass


class _PageItems(list):
    """List-compatible page result that records whether the service had more rows."""
    __slots__ = ('truncated',)

    def __init__(self, values=(), truncated=False):
        super().__init__(values)
        self.truncated = bool(truncated)


_STATE_PATH_LOCKS = {}
_STATE_PATH_LOCKS_GUARD = threading.Lock()
# 正在后台预热下一页 TG 频道的任务：键 = (缓存目录, 频道, 页码)。
def _transient_disconnect(exc):
    """连接被对端/代理直接断开（非超时）：这类错误立即重试一次通常就能成功。"""
    import http.client
    seen = 0
    while exc is not None and seen < 4:
        if isinstance(exc, (socket.timeout, TimeoutError)):
            return False
        if isinstance(exc, (ssl.SSLEOFError, ssl.SSLZeroReturnError, http.client.RemoteDisconnected,
                            http.client.IncompleteRead, ConnectionResetError, ConnectionAbortedError,
                            BrokenPipeError)):
            return True
        text = str(exc)
        if 'UNEXPECTED_EOF' in text or 'EOF occurred' in text:
            return True
        exc = getattr(exc, 'reason', None) if isinstance(exc, urllib.error.URLError) else None
        seen += 1
    return False


_TG_PREFETCH_INFLIGHT = {}
_TG_PREFETCH_LOCK = threading.Lock()


@contextmanager
def _locked_state_path(path, timeout=8.0):
    """Serialize read/merge/replace for state snapshots within and across processes."""
    path = os.path.normcase(os.path.abspath(path))
    with _STATE_PATH_LOCKS_GUARD:
        local_lock = _STATE_PATH_LOCKS.setdefault(path, threading.RLock())
    local_lock.acquire()
    fh = None
    locked = False
    lock_path = path + '.lock'
    try:
        os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
        fh = open(lock_path, 'a+b')
        fh.seek(0, os.SEEK_END)
        if fh.tell() == 0:
            fh.write(b'\0')
            fh.flush()
        deadline = time.monotonic() + timeout
        if os.name == 'nt':
            import msvcrt
            while True:
                fh.seek(0)
                try:
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    locked = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise PikPakError('等待 PikPak 状态文件锁超时')
                    time.sleep(0.025)
        else:
            import fcntl
            while True:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise PikPakError('等待 PikPak 状态文件锁超时')
                    time.sleep(0.025)
        yield
    finally:
        if fh:
            if locked:
                if os.name == 'nt':
                    import msvcrt
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            fh.close()
        local_lock.release()


def _b64e(text):
    raw = text.encode('utf-8') if isinstance(text, str) else text
    return base64.urlsafe_b64encode(raw).decode('ascii').rstrip('=')


def _b64d(text):
    pad = '=' * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad).decode('utf-8', 'replace')


def _pack(obj):
    return _b64e(json.dumps(obj, ensure_ascii=False, separators=(',', ':')))


def _unpack(text):
    try:
        raw = str(text or '').strip()
        if raw.startswith('{'):
            obj = json.loads(raw)
        else:
            obj = json.loads(_b64d(raw))
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def _human_size(num):
    try:
        n = float(num or 0)
    except Exception:
        return ''
    for unit in ('B', 'KB', 'MB', 'GB', 'TB'):
        if n < 1024 or unit == 'TB':
            return ('%.1f %s' % (n, unit)) if unit != 'B' else ('%d B' % n)
        n /= 1024.0
    return ''


def _is_image(item):
    mime = str(item.get('mime_type') or '').lower()
    if mime.startswith('image/'):
        return True
    name = str(item.get('name') or '')
    ext = os.path.splitext(name)[1].lower()
    return ext in IMAGE_EXT


def _is_video(item):
    mime = str(item.get('mime_type') or '').lower()
    if mime.startswith('video/'):
        return True
    name = str(item.get('name') or '')
    ext = os.path.splitext(name)[1].lower()
    return ext in VIDEO_EXT


def _natural_key(name):
    # 只看文件名本身（去掉文件夹路径前缀），避免不同目录的相同前缀打乱整季顺序
    base = str(name or '').replace('\\', '/').rsplit('/', 1)[-1]
    return [int(x) if x.isdigit() else x.lower()
            for x in re.split(r'(\d+)', base)]


_GOOGLE_ARTICLE_HOSTS = {'pikpakss.com', 'www.pikpakss.com'}
# Some exits redirect Google to a country domain; keep known official hosts in scope.
_GOOGLE_COUNTRY_HOSTS = {
    'google.com.hk', 'google.com.tw', 'google.com.sg',
    'google.co.jp', 'google.co.uk', 'google.co.kr',
    'google.de', 'google.fr', 'google.it',
}
_GOOGLE_OFFICIAL_TLDS = frozenset((
    'com', 'com.hk', 'com.tw', 'com.sg', 'co.jp', 'co.uk', 'co.kr',
    'de', 'fr', 'it',
))
_GOOGLE_HOSTS = ({'www.google.com', 'google.com'} | _GOOGLE_COUNTRY_HOSTS
                 | {'www.' + h for h in _GOOGLE_COUNTRY_HOSTS})
_GOOGLE_CSE_HOSTS = _GOOGLE_HOSTS | {'cse.google.com'} | {'cse.' + h for h in _GOOGLE_COUNTRY_HOSTS}

def _search_host_allowed(host, host_scope):
    """Only Google search scopes may use the official-domain rule; article scope stays explicit."""
    name = str(host or '').strip().lower()
    if name.endswith('.') or '..' in name:
        return False
    if name in host_scope:
        return True
    if 'google.com' not in host_scope:
        return False
    for prefix in ('www.', 'cse.', ''):
        if name.startswith(prefix + 'google.'):
            return name[len(prefix) + len('google.'):] in _GOOGLE_OFFICIAL_TLDS
    return False

_GOOGLE_CSE_DEFAULT = 'c72c141aad3a64c7b'
_PIKLIVE_CSE_DEFAULT = '5792f4cad1c9e4e22'
_PIKLIVE_REFERER = 'https://search.pikpak.fans/'
_PIKLIVE_DEFAULT_QUERY = 'PikPak'


def _google_result_url(value):
    try:
        url = urllib.parse.urlsplit(urllib.parse.urljoin('https://www.google.com/', str(value)))
        if url.hostname in _GOOGLE_HOSTS and url.path == '/url':
            query = urllib.parse.parse_qs(url.query)
            return (query.get('q') or query.get('url') or [''])[0]
        return urllib.parse.urlunsplit(url)
    except ValueError:
        return ''


def _google_share_url(value):
    try:
        url = urllib.parse.urlsplit(_google_result_url(value))
        if url.username or url.password or url.fragment or url.port not in (None, 443, 80):
            return ''
        return _tg_share_url(urllib.parse.urlunsplit(url))
    except ValueError:
        return ''


def _google_article_url(value):
    try:
        url = urllib.parse.urlsplit(str(value))
        return (url.scheme == 'https' and url.hostname in _GOOGLE_ARTICLE_HOSTS
                and not url.username and not url.password and url.port in (None, 443))
    except ValueError:
        return False


class _GoogleHtmlResults(HTMLParser):
    def __init__(self):
        super().__init__(); self.rows = []; self.link = ''; self.title = None; self.next = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'a':
            self.link = _google_result_url(attrs.get('href') or '')
            if (attrs.get('id') == 'pnnext' or attrs.get('rel') == 'next'
                    or ('/search?' in (attrs.get('href') or '') and 'start=' in (attrs.get('href') or ''))):
                self.next = True
        if tag == 'h3':
            self.title = []

    def handle_data(self, data):
        if self.title is not None:
            self.title.append(data)

    def handle_endtag(self, tag):
        if tag == 'h3' and self.title is not None:
            if _google_share_url(self.link) or _google_article_url(self.link):
                self.rows.append({'url': self.link, 'title': ''.join(self.title), 'snippet': ''})
            self.title = None
        if tag == 'a':
            self.link = ''


def _google_parse_html(text):
    parser = _GoogleHtmlResults(); parser.feed(text)
    if parser.rows:
        return {'status': 'ok', 'items': parser.rows, 'next': parser.next}
    if re.search(r'cf-chl-|challenge-platform|g-recaptcha|/sorry/|unusual traffic|Just a moment', text, re.I):
        return {'status': 'verify'}
    if re.search(r'没有找到|找不到和您查询|did not match any documents|No results found', text, re.I):
        return {'status': 'ok', 'items': [], 'next': False}
    if re.search(r'enable.*JavaScript|enablejs', text, re.I):
        return {'status': 'javascript'}
    return {'status': 'pending'}


class _GoogleArticleLinks(HTMLParser):
    """Associate a code only within a small block containing exactly one share."""
    def __init__(self):
        super().__init__(); self.blocks = []; self.stack = []; self.skip = 0; self.anchor = None

    def handle_starttag(self, tag, attrs):
        if tag in ('script', 'style', 'nav', 'header', 'footer', 'aside'):
            self.skip += 1
        if self.skip:
            return
        if tag in ('p', 'li', 'div', 'article', 'main', 'section'):
            block = {'tag': tag, 'text': [], 'links': []}
            self.blocks.append(block); self.stack.append(block)
        if tag == 'a':
            url = _google_share_url(dict(attrs).get('href') or '')
            self.anchor = {'url': url, 'title': []} if url else None
            if self.anchor:
                for block in self.stack:
                    block['links'].append(self.anchor)
                if not self.stack:
                    self.blocks.append({'text': [], 'links': [self.anchor]})

    def handle_endtag(self, tag):
        if tag in ('script', 'style', 'nav', 'header', 'footer', 'aside'):
            self.skip = max(0, self.skip - 1); return
        if self.skip:
            return
        if tag == 'a':
            self.anchor = None
        if self.stack and self.stack[-1].get('tag') == tag:
            self.stack.pop()

    def handle_data(self, text):
        if self.skip:
            return
        for block in self.stack:
            block['text'].append(text)
        if self.anchor:
            self.anchor['title'].append(text)

    def results(self):
        rows = {}
        # Inner/smaller blocks win; never use a page-wide code for multiple links.
        for block in reversed(self.blocks):
            links = block['links']; unique = {it['url'] for it in links}
            text = ' '.join(block['text'])
            codes = re.findall(r'(?:提取码|访问码|密码|pass\s*code)\s*[:：]?\s*([A-Za-z0-9]{4,12})', text, re.I)
            for it in links:
                url = it['url']; identity = url.split('?', 1)[0]
                if identity in rows:
                    continue
                if len(unique) == 1 and len(set(codes)) == 1 and len(text) < 1000 and not urllib.parse.urlsplit(url).query:
                    url += '?pwd=' + urllib.parse.quote(codes[0])
                rows[identity] = {'url': url, 'title': ''.join(it['title']).strip()[:180]}
        return list(reversed(list(rows.values())))[:40]


def _google_target(keyword, page):
    query = str(keyword)[:160] + ' (site:mypikpak.com/s/ OR site:mypikpak.net/s/ OR site:pikpak.me/s/ OR site:pikpak.com/s/ OR site:pikpakss.com)'
    return 'https://www.google.com/search?' + urllib.parse.urlencode({
        'q':query, 'num':10, 'start':(max(1,min(10,int(page)))-1)*10, 'hl':'zh-CN', 'gbv':'1'})


def _google_cse_options(text):
    # Bootstrap is a public JS wrapper around a JSON object; never evaluate remote JS.
    match = re.search(r'\}\)\(\s*(\{[\s\S]*\})\s*\);?\s*$', text)
    if not match:
        raise ValueError('Search component changed')
    options = json.loads(match.group(1))
    for name in ('cx', 'cse_token', 'cselibVersion'):
        if not isinstance(options.get(name), str) or not options[name] or len(options[name]) > 4096:
            raise ValueError('Search component parameter missing')
    return options


def _google_cse_result(text, page):
    match = re.fullmatch(r'\s*(?:/\*[\s\S]*?\*/\s*)?google\.search\.cse\.py\(\s*(\{[\s\S]*\})\s*\);?\s*', text)
    if not match:
        parsed = _google_parse_html(text)
        return {'status': parsed['status'] if parsed.get('status') in ('verify', 'javascript') else 'format'}
    data = json.loads(match.group(1))
    if not isinstance(data, dict):
        return {'status': 'format'}
    if data.get('error'):
        error = data['error']
        return {'status': 'verify' if isinstance(error, dict) and error.get('code') in (403, 429) else 'http-status'}
    cursor = data.get('cursor') if isinstance(data.get('cursor'), dict) else {}
    # Search Element omits results entirely for a legitimate zero-hit response.
    if ('results' not in data and isinstance(cursor.get('currentPageIndex'), int)
            and isinstance(cursor.get('searchResultTime'), str) and 'findMoreOnGoogle' in data
            and not cursor.get('pages')):
        return {'status': 'ok', 'items': [], 'next': False, 'provider': 'google-cse'}
    if not isinstance(data.get('results'), list):
        return {'status': 'format'}
    items = []
    for row in data['results'][:30]:
        if not isinstance(row, dict):
            continue
        url = str(row.get('unescapedUrl') or row.get('url') or '')
        if not (_google_share_url(url) or _google_article_url(url)):
            continue
        items.append({'url': url, 'title': str(row.get('titleNoFormatting') or row.get('title') or 'PikPak 分享'),
                      'snippet': str(row.get('contentNoFormatting') or row.get('content') or '')[:700]})
    next_page = page < 10 and any(isinstance(row, dict) and str(row.get('start', '')).isdigit()
                    and int(row['start']) > (page - 1) * 10 for row in (cursor.get('pages') or []))
    return {'status': 'ok', 'items': items, 'next': next_page, 'provider': 'google-cse'}


def _google_cse_fetch(spider, keyword, page, cx=None, referer='https://so.pikpakss.com/', budget=None):
    """Read a public Google Search Element without calling a site's private API."""
    page = max(1, min(10, int(page)))
    cx = str(cx or spider.ext.get('google_cx') or _GOOGLE_CSE_DEFAULT)
    referer = str(referer or 'https://so.pikpakss.com/')
    if not re.fullmatch(r'[A-Za-z0-9:_-]{6,100}', cx):
        return {'status': 'invalid-config'}
    try:
        seconds = max(0.5, min(8.0, float(budget))) if budget is not None else 8.0
    except (TypeError, ValueError):
        seconds = 8.0
    deadline = time.monotonic() + seconds
    try:
        opener = _google_opener(spider, 'https://cse.google.com/', _GOOGLE_CSE_HOSTS, False)
        bootstrap = 'https://cse.google.com/cse.js?' + urllib.parse.urlencode({'cx': cx, 'hl': 'zh-CN'})
        response = _google_read(opener, bootstrap, deadline, 512000, 'text/javascript', referer)
        if response['status'] != 'ok':
            return {'status': response['status']}
        try:
            options = _google_cse_options(response['text'])
        except (ValueError, TypeError):
            parsed = _google_parse_html(response['text'])
            return {'status': parsed['status'] if parsed.get('status') in ('verify', 'javascript') else 'format'}
        if options['cx'] != cx:
            return {'status': 'format'}
        params = {'rsz': 'filtered_cse', 'num': '10', 'hl': 'zh-CN', 'source': 'gcsc',
                  'cselibv': options['cselibVersion'], 'cx': cx, 'q': str(keyword)[:160],
                  'safe': 'off', 'cse_tok': options['cse_token'], 'callback': 'google.search.cse.py',
                  'rurl': referer}
        if page > 1:
            params['start'] = str((page - 1) * 10)
        if isinstance(options.get('exp'), list):
            params['exp'] = ','.join(str(value) for value in options['exp'][:10])
        target = 'https://cse.google.com/cse/element/v1?' + urllib.parse.urlencode(params)
        response = _google_read(opener, target, deadline, 2000000, '*/*', referer)
        if response['status'] != 'ok':
            return {'status': response['status']}
        return _google_cse_result(response['text'], page)
    except (ValueError, TypeError, KeyError, json.JSONDecodeError):
        return {'status': 'format'}
    except Exception:
        return {'status': 'network'}


class _CredentialRedirectHandler(urllib.request.HTTPRedirectHandler):
    _SENSITIVE = frozenset(('authorization', 'proxy-authorization', 'cookie', 'x-captcha-token'))

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        source = urllib.parse.urlsplit(req.full_url)
        target = urllib.parse.urlsplit(urllib.parse.urljoin(req.full_url, newurl))
        request_headers = dict(getattr(req, 'headers', {}) or {})
        request_headers.update(getattr(req, 'unredirected_hdrs', {}) or {})
        carries = any(str(k).lower() in self._SENSITIVE for k in request_headers)

        def origin(parts):
            try:
                port = parts.port or (443 if parts.scheme.lower() == 'https' else 80)
            except ValueError:
                return None
            return (parts.scheme.lower(), (parts.hostname or '').lower(), port)

        if carries and origin(source) != origin(target):
            raise PikPakError('已阻止携带认证信息的跨域重定向')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class _GoogleRedirect(urllib.request.HTTPRedirectHandler):
    def __init__(self, allowed):
        super().__init__(); self.allowed = allowed; self.hops = 0

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        self.hops += 1
        target = urllib.parse.urlsplit(newurl)
        if (self.hops > 3 or target.scheme != 'https' or not _search_host_allowed(target.hostname, self.allowed)
                or target.username or target.password or target.port not in (None,443)):
            raise _GoogleRedirectError('redirect')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class _GoogleRedirectError(PikPakError):
    pass


def _google_opener(spider, url, allowed, article=False):
    target = urllib.parse.urlsplit(url)
    enabled, inherited = spider._winbox_proxy()
    proxy = spider.proxy or (inherited if enabled else '')
    jar = http.cookiejar.CookieJar()
    handlers = [urllib.request.ProxyHandler({'http':proxy,'https':proxy} if proxy else {}),
                urllib.request.HTTPCookieProcessor(jar), _GoogleRedirect(allowed),
                urllib.request.HTTPSHandler(context=ssl.create_default_context())]
    opener = urllib.request.build_opener(*handlers)
    # Optional manually supplied search-site cookie is separate from PikPak auth and domain-scoped.
    cookie = str(spider.ext.get('google_cookie' if not article else 'google_article_cookie') or '').strip()
    if cookie and not re.search(r'[\r\n]', cookie):
        for pair in cookie.split(';'):
            name, sep, value = pair.strip().partition('=')
            if sep and name:
                jar.set_cookie(http.cookiejar.Cookie(0,name,value,None,False,target.hostname,False,
                    False,'/',True,True,None,True,None,None,{},False))
    return opener


def _google_read(opener, url, deadline, max_bytes=2000000, accept='text/html', referer=''):
    headers = {'User-Agent':UA,'Accept':accept,
                                               'Accept-Language':'zh-CN,zh;q=0.9,en;q=0.7',
                                               'Accept-Encoding':'identity'}
    if referer:
        headers['Referer'] = referer
    req = urllib.request.Request(url, headers=headers)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return {'status': 'timeout'}
    try:
        try:
            response = opener.open(req, timeout=min(7, remaining))
        except urllib.error.HTTPError as error:
            response = error
        with response:
            raw = response.read(max_bytes+1)
            status = response.code
            final = response.geturl()
            if len(raw)>max_bytes: return {'status':'too-large'}
            if time.monotonic() > deadline: return {'status':'timeout'}
            text = raw.decode('utf-8','replace')
            final_url = urllib.parse.urlsplit(final)
            if '/sorry/' in final_url.path or status in (403,429): return {'status':'verify'}
            if status != 200: return {'status':'http-status'}
            return {'status':'ok','text':text}
    except _GoogleRedirectError:
        return {'status':'redirect'}
    except (TimeoutError, socket.timeout):
        return {'status':'timeout'}
    except Exception:
        return {'status':'network'}


def _google_http(spider, url, article=False):
    # Search is independent of the authenticated PikPak opener: never forward Token/cookies.
    allowed = _GOOGLE_ARTICLE_HOSTS if article else _GOOGLE_HOSTS
    target = urllib.parse.urlsplit(url)
    if (target.scheme != 'https' or not _search_host_allowed(target.hostname, allowed) or target.username
            or target.password or target.port not in (None,443)):
        return {'status':'invalid-request'}
    opener = _google_opener(spider, url, allowed, article)
    response = _google_read(opener, url, time.monotonic()+7)
    if response['status'] != 'ok': return response
    parsed = _google_parse_html(response['text'])
    if parsed.get('status') == 'verify': return parsed
    if article:
        if parsed.get('status') == 'javascript': return parsed
        return {'status':'ok','html':response['text']}
    return parsed


# ---- PikPak Fans 公共目录（仅按需读取站点公开目录，不读取本地用户数据） ----
_FANS_BASE_URL = 'https://share.pikpak.fans/'
_FANS_DATA_URL = _FANS_BASE_URL + 'data.js'
_FANS_BLOCKED_URL = _FANS_BASE_URL + 'api/blocked-shares'
_FANS_CATEGORY_OPTIONS = [
    ('all', '全部'),
    ('recent', '最近更新'),
    ('myfans', 'MyFans/CandFans'),
    ('onlyfans', 'OnlyFans'),
    ('fc2', 'FC2 PPV'),
    ('twitter', 'Twitter 福利姬'),
    ('cosplay', 'Cosplay 同人'),
    ('cn', '华语名优'),
    ('jav', 'LTX AV 无码去码'),
    ('aidrama', 'AI 短剧'),
    ('collections', '精选合集'),
]
_FANS_CATEGORY_LABELS = dict(_FANS_CATEGORY_OPTIONS)
_FANS_CACHE = {'t': 0.0, 'items': [], 'blocked': set()}
_FANS_CACHE_LOCK = threading.Lock()


def _fans_decode_url(encoded):
    try:
        text = str(encoded or '').strip()
        if not text:
            return ''
        rev = text[::-1]
        raw = base64.b64decode(rev + '=' * (-len(rev) % 4))
        return raw.decode('utf-8', 'replace').strip()
    except Exception:
        return ''


def _fans_share_id(url):
    match = re.search(r'/s/([A-Za-z0-9_-]+)', str(url or ''))
    return match.group(1) if match else ''


def _fans_is_share_url(url):
    try:
        parsed = urllib.parse.urlsplit(str(url or ''))
        if parsed.scheme != 'https' or (parsed.hostname or '').lower() != 'mypikpak.com':
            return False
        if parsed.username or parsed.password or parsed.port:
            return False
        return bool(re.match(r'^/s/[A-Za-z0-9_-]+(?:/|$)', parsed.path or ''))
    except ValueError:
        return False


def _fans_public_urls(item):
    raw = item.get('encodedUrls') if isinstance(item.get('encodedUrls'), list) else []
    if not raw:
        raw = [item.get('encodedUrl')]
    urls = []
    for value in raw:
        url = _fans_decode_url(value)
        if url and _fans_is_share_url(url) and url not in urls:
            urls.append(url)
    return urls


def _fans_parse_catalog(text):
    match = re.search(r"decodePayload\(\s*(['\"])([^'\"]+)\1\s*\)", str(text or ''))
    if not match:
        raise ValueError('data.js 格式变化（未找到 decodePayload）')
    payload = match.group(2)[::-1]
    raw = base64.b64decode(payload + '=' * (-len(payload) % 4))
    data = json.loads(raw.decode('utf-8', 'replace'))
    if not isinstance(data, list):
        raise ValueError('data.js 目录不是数组')
    out = []
    for index, item in enumerate(data):
        if not isinstance(item, dict):
            continue
        titles = item.get('titles') if isinstance(item.get('titles'), dict) else {}
        title = ''
        for lang in ('zh', 'zh-hant', 'en', 'ja'):
            val = ' '.join(str(titles.get(lang) or '').split())
            if val:
                title = val
                break
        if not title:
            title = ' '.join(str(item.get('original') or '').split()) or 'PikPak 分享'
        search_parts = [title, str(item.get('original') or '')]
        if isinstance(item.get('searchTitles'), list):
            search_parts.extend(str(x or '') for x in (item.get('searchTitles') or []))
        search_parts.extend(str(x or '') for x in titles.values())
        search_text = ' '.join(' '.join(search_parts).split()).lower()
        urls = _fans_public_urls(item)
        if not urls:
            continue
        thumb = str(item.get('thumb') or '').strip()
        if thumb and not thumb.lower().startswith(('http://', 'https://')):
            thumb = urllib.parse.urljoin(_FANS_BASE_URL, thumb.lstrip('/'))
        out.append({
            'key': str(item.get('resourceId') or item.get('id') or ('fans-%d' % index)),
            'title': title,
            'search': search_text,
            'category': str(item.get('category') or '').strip().lower(),
            'order': int(item.get('categoryOrder') or 999),
            'activity': int(item.get('activityAt') or 0),
            'thumb': thumb,
            'urls': urls,
            'is_collection': bool(item.get('isCollection')),
            'index': index,
        })
    return out


def _fans_relative_time(activity, now_ms=None):
    try:
        stamp = int(activity or 0)
    except Exception:
        stamp = 0
    if stamp <= 0:
        return ''
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    age = now - stamp
    if age < 0:
        return ''
    hours = age // 3600000
    if hours < 1:
        return '刚刚'
    if hours < 24:
        return '%d 小时前' % hours
    days = hours // 24
    if days < 7:
        return '%d 天前' % days
    try:
        return time.strftime('%m-%d', time.localtime(stamp / 1000.0))
    except Exception:
        return ''


def _fans_split_title(item):
    raw = str(item.get('title') or '')
    if item.get('is_collection'):
        return raw, ''
    match = re.search(r'\[([^\]]+)\]\s*$', raw)
    if not match:
        return raw, ''
    parts = []
    for part in re.split(r'[\s,，、]+', match.group(1)):
        if not part:
            continue
        if (re.search(r'\d+(?:\.\d+)?\s*(?:G|GB|T|TB)$', part, re.I)
                or re.fullmatch(r'\d+\s*V', part, re.I)
                or re.fullmatch(r'P\d+', part, re.I)):
            parts.append(part)
    if not parts:
        return raw, ''
    return (raw[:match.start()].strip() or raw), ' · '.join(parts)


class Spider(object):
    def __init__(self):
        self.ext = {}
        self.proxy = ''
        self.token = ''
        self.channels = []
        self.timeout = 20
        # 单文件兼容两端：手机内存/算力有限，默认收紧；桌面保持大列表
        self.max_files = 300 if MOBILE else 800
        self.page_size = 800
        self.max_depth = 3
        self.max_folders = 40 if MOBILE else 120
        self.detail_budget = 15
        self.use_token_restore = False
        self.remember_recent = True
        self.tg_pages = 2
        self.http = None
        self.jar = http.cookiejar.CookieJar()
        self._cap = {}
        self._cap_lock = threading.Lock()
        self._share_cache = {}
        self._files_cache = {}
        # 搜索结果缺图时复用分享首个目录页，避免重复请求并缓存空结果。
        self._share_preview_pages = {}
        self._share_preview_cache = {}
        self._transient_cache = False
        self._state_path = ''
        self._state = {'recent': [], 'created': [], 'csv': [], 'csv_batches': [], 'csv_current': '', 'tg_channels': [], 'paste': [], 'restore_pending': {}}
        self._state_baseline = copy.deepcopy(self._state)
        self._state_lock = threading.RLock()
        # TG 页面名称查询可以并发；串行化磁盘缓存写入，避免多个 worker
        # 同时 replace 同一个临时文件而丢失已经查到的标题。
        self._disk_cache_lock = threading.RLock()
        self._disk_cache = {}
        self._disk_cache_mtime = 0.0
        # TG 缓存按“读最新 → 合并单条 → 原子替换”更新，避免并发频道互相覆盖。
        self._tg_cache_lock = threading.RLock()
        self._prefill_done = False

    # ------------------------------------------------------------------ 生命周期
    def getName(self):
        return 'PikPak 网盘'

    def init(self, extend=''):
        self.ext = self._parse_ext(extend)
        self.proxy = str(self.ext.get('proxy') or self.ext.get('代理') or '').strip()
        if self.proxy and '://' not in self.proxy:
            self.proxy = 'http://' + self.proxy
        if MOBILE and not self.proxy:
            # 懒人包：手机上一个文件搞定，自动读 App 代理配置 / 本地端口 / 直连
            self.proxy = _auto_proxy()
        token = (self.ext.get('token') or self.ext.get('PikPakToken')
                 or self.ext.get('pikpak_token') or self.ext.get('pikpak') or '')
        token = str(token).strip()
        if token and not token.lower().startswith('bearer '):
            token = 'Bearer ' + token
        self.token = token
        self.channels = self._parse_channels(self.ext.get('channels') or self.ext.get('频道'))
        self.timeout = self._int(self.ext.get('timeout'), 20, 5, 120)
        self.max_files = self._int(self.ext.get('max_files'), 300 if MOBILE else 800, 20, 5000)
        # CSV 导入条数上限：0 = 不限制（默认），一次导入就是一批
        self.max_csv = self._int(self.ext.get('max_csv'), 0, 0, 1000000)
        print('[pikpak] 脚本版本 2026-12-21-piklive-mobile-fast max_csv=%d（0=不限制）' % self.max_csv)
        # 分页默认跟随 max_files：一个目录最多也就这么多条，没必要再单独截一刀
        # +20 是给顶部两个「播放整个文件夹」入口留的余量，避免刚好差一条又翻页
        self.page_size = self._int(self.ext.get('page_size'), self.max_files + 20, 20, 5000)
        self.max_depth = self._int(self.ext.get('max_depth'), 3, 1, 20)
        self.max_folders = self._int(self.ext.get('max_folders'), 40 if MOBILE else 120, 5, 1000)
        self.detail_budget = self._int(self.ext.get('detail_budget'), 15, 5, 120)
        self.tg_pages = self._int(self.ext.get('tg_pages'), 2, 1, 10)
        self.tg_cache_ttl = self._int(self.ext.get('tg_cache_ttl'), 300, 30, 3600)
        self.use_token_restore = _bool_setting(self.ext.get('use_token_restore'), False)
        self.auto_quality = _bool_setting(self.ext.get('auto_quality'), True)
        # 线路切换的显著性阈值：实测抖动可达 2 倍，转码不到这个倍数就不切，
        # 避免因噪声来回换线路、也保住原画画质。设为 0 可关闭实测（回到固定策略）。
        self.quality_probe_ratio = self._float(self.ext.get('quality_probe_ratio'), 1.3, 0.0, 10.0)
        self.sheet_url = str(self.ext.get('sheet_url') or '').strip()
        self.sheet_gid = str(self.ext.get('sheet_gid') or '0').strip()
        self.sheet_cache_ttl = self._int(self.ext.get('sheet_cache_ttl'), 600, 60, 86400)
        self.remember_recent = _bool_setting(self.ext.get('remember_recent'), True)
        # Win-Box 自带的 drpyS 媒体代理（多线程 + Range），默认可用来加速 PikPak 直链
        # 实测代理速度不稳定（有时比直连慢一半），默认关闭；需要时在 ext 里开启
        self.media_proxy = self.ext.get('media_proxy', False) is True
        self.media_proxy_url = str(self.ext.get('media_proxy_url')
                                   or 'http://127.0.0.1:5575/proxy')
        self.media_proxy_thread = self._int(self.ext.get('media_proxy_thread', 4), 4, 1, 16)
        self._mp_alive = None
        self._mp_check_at = 0.0
        self._chrome_sync_tried = False
        self._build_http()
        self._load_state()
        if not MOBILE:
            self._migrate_legacy_titles()
        # 老记录的「单链下钻」结果后台补齐：算一次写回 state，之后点开直达最深层
        try:
            threading.Thread(target=self._prefill_later, daemon=True).start()
        except Exception:
            pass
        if (not self.token or self._jwt_expired(self.token)) and \
                _bool_setting(self.ext.get('chrome_token_sync'), True):
            self._sync_token_from_chrome()
        if self.token and self._jwt_expired(self.token):
            print('[pikpak] token 已过期，请重新获取')

    def _sync_token_from_chrome(self):
        """Token 过期或失效时自动续期：优先长效 refresh_token，回退只读借用 Chrome access_token。"""
        self._chrome_sync_tried = True
        if self._sync_via_refresh_token():
            return True
        return self._sync_via_chrome_access_token()

    @staticmethod
    def _account_uid(token):
        """从 JWT 中读取账号标识（user_id / sub）；无效返回空串。"""
        try:
            raw = str(token or '').strip()
            if raw.lower().startswith('bearer '):
                raw = raw.split(' ', 1)[1].strip()
            seg = raw.split('.')[1]
            payload = json.loads(base64.urlsafe_b64decode(seg + '=' * (-len(seg) % 4)))
            return str(payload.get('user_id') or payload.get('sub') or '')
        except Exception:
            return ''

    def _refresh_store_path(self, uid=''):
        """长效续期凭据按账号隔离，避免多个 PikPak 源共用同一文件互相覆盖。"""
        base = os.path.dirname(self._state_path or '') or os.path.dirname(os.path.abspath(__file__))
        key = str(self.ext.get('refresh_account') or '').strip() or uid \
            or self._account_uid(self.token or self.ext.get('refresh_token') or '')
        if not key and self.ext.get('refresh_token'):
            key = hashlib.sha256(str(self.ext.get('refresh_token')).encode('utf-8')).hexdigest()[:12]
        safe = re.sub(r'[^A-Za-z0-9_-]', '', key)[:24]
        if not safe:
            return os.path.join(base, 'pikpak-refresh.json')
        return os.path.join(base, 'pikpak-refresh-%s.json' % safe)

    @staticmethod
    def _read_refresh_store(path):
        try:
            with open(path, 'r', encoding='utf-8') as fh:
                obj = json.load(fh)
            return obj if isinstance(obj, dict) else {}
        except Exception:
            return {}

    @staticmethod
    def _write_refresh_store(path, obj):
        tmp = tempfile.NamedTemporaryFile('w', encoding='utf-8',
                                          dir=os.path.dirname(path) or '.',
                                          prefix='pikpak-refresh-', delete=False)
        try:
            with tmp:
                json.dump(obj, tmp, ensure_ascii=False)
            os.replace(tmp.name, path)
        except Exception:
            try:
                os.unlink(tmp.name)
            except Exception:
                pass
            raise

    def _refresh_access_token(self, refresh_token, client_id='', deadline=None):
        """用长效 refresh_token 换取新的 access_token 和轮换后的 refresh_token。"""
        cid = client_id or CLIENT_ID
        body = urllib.parse.urlencode({
            'client_id': cid,
            'refresh_token': refresh_token,
            'grant_type': 'refresh_token',
        }).encode('utf-8')
        headers = {'Content-Type': 'application/x-www-form-urlencoded',
                   'accept': 'application/json',
                   'x-client-id': cid, 'x-device-id': DEVICE_ID}
        status, obj, _raw = self._json_req(
            USER_BASE + '/v1/auth/token', 'POST', headers, body,
            timeout=self._request_timeout(deadline))
        if status == 200 and isinstance(obj, dict) and obj.get('access_token'):
            return obj
        err = str((obj or {}).get('error') or (obj or {}).get('error_code') or '')[:80]
        raise PikPakError('刷新令牌失败（HTTP %s）：%s' % (status, err))

    @staticmethod
    def _parse_expires_at(value):
        try:
            return float(value)
        except (TypeError, ValueError):
            pass
        try:
            text = str(value or '').strip().replace('Z', '+00:00')
            dt = datetime.datetime.fromisoformat(text)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=datetime.timezone.utc)
            return dt.timestamp()
        except Exception:
            return 0.0

    def _sync_via_refresh_token(self):
        """独占持久化长效刷新令牌；跨进程加锁、按账号隔离避免轮换竞争。"""
        uid = self._account_uid(self.token)
        path = self._refresh_store_path(uid)
        legacy = os.path.join(os.path.dirname(path), 'pikpak-refresh.json')
        if path != legacy and not os.path.isfile(path) and os.path.isfile(legacy):
            old = self._read_refresh_store(legacy)
            if uid and self._account_uid(old.get('access_token')) == uid:
                self._write_refresh_store(path, old)
        profile = str(self.ext.get('chrome_profile') or '')
        try:
            with _locked_state_path(path, timeout=12.0):
                store = self._read_refresh_store(path)
                changed = False
                if not store.get('refresh_token'):
                    manual = str(self.ext.get('refresh_token') or '').strip()
                    if manual:
                        store = {'client_id': str(self.ext.get('client_id') or CLIENT_ID),
                                 'refresh_token': manual, 'access_token': '', 'expires_at': 0}
                        changed = True
                    else:
                        creds = _chrome_pikpak_credentials(profile)
                        if uid:
                            matched = [c for c in creds
                                       if self._account_uid(c.get('access_token')) == uid]
                            if matched:
                                creds = matched
                        for cred in creds:
                            store = dict(cred)
                            changed = True
                            break
                if not store.get('refresh_token'):
                    if changed:
                        self._write_refresh_store(path, store)
                    return False
                tok = str(store.get('access_token') or '').strip()
                if tok.lower().startswith('bearer '):
                    tok = tok.split(' ', 1)[1].strip()
                need_refresh = (not tok or self._jwt_expired(tok)
                                or self._parse_expires_at(store.get('expires_at')) < time.time() + 60)
                if need_refresh:
                    try:
                        obj = self._refresh_access_token(
                            store['refresh_token'], store.get('client_id') or CLIENT_ID,
                            time.monotonic() + 10)
                    except Exception as exc:
                        text = str(exc).lower()
                        if '4126' in text or 'invalid_grant' in text or '401' in text:
                            store['refresh_token'] = ''
                            store['access_token'] = ''
                            self._write_refresh_store(path, store)
                        raise
                    store['refresh_token'] = str(obj.get('refresh_token') or store['refresh_token'])
                    store['access_token'] = str(obj.get('access_token') or '')
                    store['expires_at'] = time.time() + float(obj.get('expires_in') or 7200)
                    store['client_id'] = store.get('client_id') or CLIENT_ID
                    changed = True
                candidate = 'Bearer ' + str(store.get('access_token') or '')
                previous = self.token
                self.token = candidate
                self._build_http()
                try:
                    self._drive_files('', deadline=time.monotonic() + 6)
                except Exception as exc:
                    self.token = previous
                    self._build_http()
                    text = str(exc).lower()
                    if need_refresh and ('4126' in text or 'invalid_grant' in text
                                         or '401' in text or 'unauthorized' in text):
                        store['refresh_token'] = ''
                        store['access_token'] = ''
                        self._write_refresh_store(path, store)
                    return False
                if changed:
                    self._write_refresh_store(path, store)
                # 首次无 token 时按 refresh_token 哈希建文件；拿到有效 JWT 后迁到账号 UID 文件
                target = self._refresh_store_path(self._account_uid(candidate))
                if target != path:
                    self._write_refresh_store(target, store)
                    try:
                        os.unlink(path)
                    except Exception:
                        pass
                print('[pikpak] 已使用长效刷新令牌自动同步（本次进程生效）')
                return True
        except Exception:
            return False

    def _sync_via_chrome_access_token(self):
        """只读借用 Chrome 会话中的未过期 access_token；仅本次进程生效，不写配置。"""
        profile = str(self.ext.get('chrome_profile') or '')
        candidates = _chrome_pikpak_jwts(profile)
        uid = self._account_uid(self.token)
        if uid:
            matched = [tok for tok in candidates if self._account_uid(tok) == uid]
            if matched:
                candidates = matched
        if not candidates:
            return False
        previous = self.token
        for tok in candidates[:6]:
            self.token = 'Bearer ' + tok
            self._build_http()
            try:
                self._drive_files('', deadline=time.monotonic() + 6)
            except Exception:
                continue
            print('[pikpak] 已从 Chrome 会话自动同步 Token（本次进程生效）')
            return True
        self.token = previous
        self._build_http()
        return False

    def destroy(self):
        self._save_state()

    # ------------------------------------------------------------------ 配置
    @staticmethod
    def _int(value, default, low, high):
        try:
            return max(low, min(high, int(value)))
        except Exception:
            return default

    @staticmethod
    def _float(value, default, low, high):
        try:
            return max(low, min(high, float(value)))
        except Exception:
            return default

    def _parse_ext(self, extend):
        ext = {}
        if isinstance(extend, dict):
            ext = dict(extend)
        elif isinstance(extend, str) and extend.strip():
            text = extend.strip()
            if text.startswith('{'):
                try:
                    obj = json.loads(text)
                    if isinstance(obj, dict):
                        ext = obj
                except Exception:
                    ext = {}
        side = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'pikpak-config.json')
        if os.path.isfile(side):
            try:
                with open(side, 'r', encoding='utf-8-sig') as fh:
                    obj = json.load(fh)
                if isinstance(obj, dict):
                    ext = dict(ext)
                    for k, v in obj.items():
                        # 空值不覆盖 ext：模板里留空的 "proxy": "" 曾把源里配好的代理清掉。
                        if v in ('', None, [], {}):
                            continue
                        ext[k] = v
            except Exception as exc:
                print('[pikpak] 读取 pikpak-config.json 失败: %s' % exc)
        return ext

    @staticmethod
    def _parse_channels(value):
        if isinstance(value, str):
            parts = re.split(r'[,，&|\s]+', value)
        elif isinstance(value, (list, tuple)):
            parts = [str(x) for x in value]
        else:
            parts = []
        out = []
        for part in parts:
            name = part.strip()
            if not name:
                continue
            name = re.sub(r'^https?://t\.me/(s/)?', '', name, flags=re.I)
            name = name.lstrip('@').strip('/')
            if name and name not in out:
                out.append(name)
        return out

    @staticmethod
    def _jwt_expired(token):
        try:
            payload = token.split(' ', 1)[-1].split('.')[1]
            payload += '=' * (-len(payload) % 4)
            data = json.loads(base64.urlsafe_b64decode(payload).decode('utf-8', 'replace'))
            return int(data.get('exp') or 0) < int(time.time())
        except Exception:
            return False

    # ------------------------------------------------------------------ 网络
    def _build_http(self):
        self.jar = http.cookiejar.CookieJar()
        handlers = [urllib.request.HTTPCookieProcessor(self.jar), _CredentialRedirectHandler()]
        if self.proxy:
            handlers.append(urllib.request.ProxyHandler({'http': self.proxy, 'https': self.proxy}))
        ca_file = str(self.ext.get('ca_bundle') or os.environ.get('SSL_CERT_FILE') or '').strip()
        if not ca_file and os.name == 'nt':
            runtime_ca = os.path.join(os.path.dirname(os.path.abspath(sys.executable)), 'windows-ca.pem')
            if os.path.isfile(runtime_ca):
                ca_file = runtime_ca
        ctx = ssl.create_default_context(cafile=ca_file or None)
        handlers.append(urllib.request.HTTPSHandler(context=ctx))
        self.http = urllib.request.build_opener(*handlers)
        self.http.addheaders = [('User-Agent', UA), ('Accept-Language', 'zh-CN,zh;q=0.9')]

    def _req(self, url, method='GET', headers=None, body=None, timeout=None):
        if self.http is None:
            self._build_http()
        req = urllib.request.Request(url, data=body, method=method)
        for key, value in (headers or {}).items():
            if value is None:
                continue
            req.add_header(key, str(value))
        request_timeout = timeout or self.timeout
        request_local = getattr(self, '_request_local', None)
        deadline = getattr(request_local, 'deadline', None) if request_local else None
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise PikPakError('请求预算已用完')
            request_timeout = min(request_timeout, remaining)
        # 本机代理在并发时偶发直接断连（SSL EOF / 无响应关闭 / 读一半断开）；
        # 幂等 GET 立即重试一次。超时不重试，避免把慢请求的等待翻倍。
        attempts = 2 if req.get_method() == 'GET' else 1
        for attempt in range(attempts):
            try:
                with self.http.open(req, timeout=request_timeout) as resp:
                    return resp.status, dict(resp.headers), resp.read(), resp.geturl()
            except urllib.error.HTTPError as exc:
                try:
                    data = exc.read()
                except Exception:
                    data = b''
                return exc.code, dict(exc.headers or {}), data, url
            except Exception as exc:
                if attempt + 1 < attempts and _transient_disconnect(exc):
                    if deadline is not None:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0.3:
                            raise PikPakError('网络请求失败：%s（%s）' % (exc, url.split('?')[0]))
                        request_timeout = min(request_timeout, remaining)
                    continue
                raise PikPakError('网络请求失败：%s（%s）' % (exc, url.split('?')[0]))

    def _json_req(self, url, method='GET', headers=None, body=None, timeout=None):
        status, hdrs, data, final = self._req(url, method, headers, body, timeout)
        try:
            obj = json.loads(data.decode('utf-8', 'replace'))
        except Exception:
            obj = None
        return status, obj, data

    def _request_timeout(self, deadline):
        if deadline is None:
            return None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise PikPakError('请求预算已用完')
        return min(self.timeout, remaining)

    def _captcha(self, action, deadline=None):
        if deadline is None:
            self._cap_lock.acquire()
        else:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not self._cap_lock.acquire(timeout=remaining):
                raise PikPakError('请求预算已用完')
        try:
            return self._captcha_locked(action, deadline)
        finally:
            self._cap_lock.release()

    def _captcha_locked(self, action, deadline=None):
        now = time.time()
        hit = self._cap.get(action)
        if hit and now - hit[1] < 280:
            return hit[0]
        payload = {
            'client_id': CLIENT_ID,
            'action': action,
            'device_id': DEVICE_ID,
            'captcha_token': '',
            'meta': {
                'captcha_sign': CAPTCHA_SIGN,
                'client_version': 'undefined',
                'package_name': 'drive.mypikpak.com',
                'user_id': '',
                # 这个签名与时间戳是绑定的一组；换成当前时间会报 invalid captcha_sign
                'timestamp': '1758527222654',
            },
        }
        status, obj, raw = self._json_req(
            USER_BASE + '/v1/shield/captcha/init', 'POST',
            {'Content-Type': 'application/json', 'x-client-id': CLIENT_ID,
             'x-device-id': DEVICE_ID},
            json.dumps(payload).encode('utf-8'), timeout=self._request_timeout(deadline))
        token = str((obj or {}).get('captcha_token') or '')
        if not token:
            text = raw.decode('utf-8', 'replace')[:200]
            if status == 200 and '"captcha_token"' not in text:
                raise PikPakError('获取 PikPak 验证令牌失败：%s' % text)
            raise PikPakError('获取 PikPak 验证令牌失败（HTTP %s）：%s' % (status, text))
        self._cap[action] = (token, now)
        return token

    def _api(self, path, params=None, method='GET', body=None, action=None, auth=False, deadline=None):
        url = API_BASE + path
        if params:
            url += '?' + urllib.parse.urlencode(params, doseq=True)
        headers = {'accept': 'application/json', 'x-client-id': CLIENT_ID,
                   'x-device-id': DEVICE_ID}
        if auth:
            if not self.token:
                raise AuthRequired('该操作需要 PikPak Token，请在源的 ext 里填 token')
            headers['authorization'] = self.token
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode('utf-8')
            headers['content-type'] = 'application/json'

        actions = [action or ('%s:%s' % (method, path))]
        alt = 'GET:/drive/v1/share/file_info'
        if alt not in actions:
            actions.append(alt)

        last = None
        for idx, act in enumerate(actions):
            hdrs = dict(headers)
            try:
                hdrs['x-captcha-token'] = self._captcha(act, deadline)
            except PikPakError as exc:
                last = exc
                continue
            status, obj, raw = self._json_req(url, method, hdrs, data, timeout=self._request_timeout(deadline))
            if status == 200 and obj is not None and not obj.get('error'):
                return obj
            text = raw.decode('utf-8', 'replace')
            last = PikPakError(self._api_error(status, obj, text))
            # 配置里的 JWT 尚未过期但服务端已失效时，只读 Chrome 会话补同步一次并重试
            if status == 401 and auth and not getattr(self, '_chrome_sync_tried', True) \
                    and _bool_setting(self.ext.get('chrome_token_sync'), True):
                if self._sync_token_from_chrome():
                    hdrs['authorization'] = self.token
                    try:
                        hdrs['x-captcha-token'] = self._captcha(act, deadline)
                    except PikPakError:
                        pass
                    status, obj, raw = self._json_req(
                        url, method, hdrs, data, timeout=self._request_timeout(deadline))
                    if status == 200 and obj is not None and not obj.get('error'):
                        return obj
                    text = raw.decode('utf-8', 'replace')
                    last = PikPakError(self._api_error(status, obj, text))
            # 验证令牌类错误换一组 action 再试一次
            if idx + 1 < len(actions) and ('captcha' in text.lower() or status in (400, 403)):
                self._cap.pop(act, None)
                continue
            break
        raise last or PikPakError('PikPak 接口调用失败')

    @staticmethod
    def _api_error(status, obj, text):
        code = str((obj or {}).get('error_code') or '')
        desc = str((obj or {}).get('error_description') or (obj or {}).get('error') or '')
        raw = (desc or text or '')[:260]
        if 'PROHIBITED' in text or '当前地区' in raw or '地区不可用' in raw:
            return ('PikPak 分享接口在当前地区不可用（PROHIBITED）。'
                    '请配置 proxy 走代理后重试，例如 {"proxy":"http://127.0.0.1:7890"}')
        if status == 401 or code == '16' or 'unauthorized' in raw.lower():
            return 'PikPak 授权失败（HTTP %s）：%s。请重新复制 authorization' % (status, raw)
        return 'PikPak 接口错误（HTTP %s%s）：%s' % (status, (', code ' + code) if code else '', raw)

    # ------------------------------------------------------------------ 状态
    def _dc_save_all(self):
        """Persist the whole disk cache once after a migration pass."""
        try:
            with self._disk_cache_lock:
                path = self._cache_file()
                if not path:
                    return False
                tmp = path + '.tmp'
                with open(tmp, 'w', encoding='utf-8') as fh:
                    json.dump(self._disk_cache, fh, ensure_ascii=False)
                os.replace(tmp, path)
                return True
        except Exception:
            return False

    def _load_state(self):
        base = os.path.dirname(os.path.abspath(__file__)) if '__file__' in globals() else os.getcwd()
        path = os.path.join(base, 'pikpak-state.json')
        legacy = os.path.join(tempfile.gettempdir(), 'winbox-pikpak-state.json')
        # 老版本把记录写在临时目录，导致换进程后读不到；这里做一次性迁移
        try:
            if not os.path.isfile(path) and os.path.isfile(legacy):
                with open(legacy, 'r', encoding='utf-8-sig') as fh:
                    old_obj = json.load(fh)
                if isinstance(old_obj, dict) and (old_obj.get('recent') or old_obj.get('created')):
                    with open(path, 'w', encoding='utf-8') as fh:
                        json.dump(old_obj, fh, ensure_ascii=False)
                    print('[pikpak] 已迁移 %d 条解析记录' % len(old_obj.get('recent') or []))
        except Exception as exc:
            print('[pikpak] 迁移解析记录失败：%s' % str(exc)[:80])
        try:
            if os.access(os.path.dirname(path), os.W_OK):
                self._state_path = path
            else:
                self._state_path = legacy
            if os.path.isfile(self._state_path):
                with open(self._state_path, 'r', encoding='utf-8-sig') as fh:
                    obj = json.load(fh)
                if isinstance(obj, dict):
                    self._state['recent'] = obj.get('recent') if isinstance(obj.get('recent'), list) else []
                    # 老数据里同一分享的根目录/子目录会各存一条：按分享 ID 收敛，
                    # 保留最新的那条（列表本身是新→旧）。
                    _seen = set()
                    _kept = []
                    for _x in self._state['recent']:
                        if not isinstance(_x, dict):
                            continue
                        _sid, _p = self._parse_share(str(_x.get('u') or ''))
                        _k = _sid or str(_x.get('u') or '')
                        if _k in _seen:
                            continue
                        _seen.add(_k)
                        _kept.append(_x)
                    self._state['recent'] = _kept
                    self._state['created'] = obj.get('created') if isinstance(obj.get('created'), list) else []
                    self._state['csv'] = obj.get('csv') if isinstance(obj.get('csv'), list) else []
                    # 批次信息也要恢复，否则重启后被当成一份「历史导入」
                    self._state['csv_batches'] = obj.get('csv_batches') if isinstance(obj.get('csv_batches'), list) else []
                    self._state['csv_current'] = str(obj.get('csv_current') or '')
                    self._state['tg_channels'] = obj.get('tg_channels') if isinstance(obj.get('tg_channels'), list) else []
                    # 手机「粘贴批量导入」中间结果，重启后仍可继续导入
                    self._state['paste'] = obj.get('paste') if isinstance(obj.get('paste'), list) else []
                    self._state['restore_pending'] = obj.get('restore_pending') if isinstance(obj.get('restore_pending'), dict) else {}
        except Exception:
            pass
        self._dc_load()
        self._upgrade_recent_play_ids()
        if MOBILE:
            # 手机上 App 可能另存了一份源数据（换包/升级时），合进来避免记录丢失
            self._merge_phone_sync()
        self._heal_stored_passwords()
        self._state_baseline = copy.deepcopy(self._state)

    def _cache_file(self):
        base = os.path.dirname(self._state_path) if self._state_path else tempfile.gettempdir()
        return os.path.join(base, 'pikpak-cache.json')

    def _dc_load(self):
        try:
            with self._disk_cache_lock:
                path = self._cache_file()
                if os.path.isfile(path):
                    with open(path, encoding='utf-8') as fh:
                        obj = json.load(fh)
                    if isinstance(obj, dict):
                        self._disk_cache = obj
                    self._disk_cache_mtime = os.path.getmtime(path)
        except Exception:
            self._disk_cache = {}

    def _dc_get(self, kind, key, ttl):
        with self._disk_cache_lock:
            entry = (self._disk_cache.get(kind) or {}).get(self._cache_key(kind, key))
            if isinstance(entry, dict) and entry.get('t', 0) + ttl > time.time():
                return entry.get('v')
            return None

    def _dc_set(self, kind, key, value):
        try:
            with self._disk_cache_lock:
                bucket = self._disk_cache.setdefault(kind, {})
                bucket[self._cache_key(kind, key)] = {'v': value, 't': time.time()}
                if len(bucket) > 500:
                    for k in list(bucket)[:200]:
                        bucket.pop(k, None)
                if getattr(self, '_transient_cache', False):
                    return
                path = self._cache_file()
                self._dc_absorb_newer(path)
                tmp = path + '.tmp'
                with open(tmp, 'w', encoding='utf-8') as fh:
                    json.dump(self._disk_cache, fh, ensure_ascii=False)
                os.replace(tmp, path)
                try:
                    self._disk_cache_mtime = os.path.getmtime(path)
                except OSError:
                    pass
        except Exception:
            pass

    def _dc_absorb_newer(self, path):
        """写盘前并入别的写入者（后台预取）已落盘的更新条目，避免整份覆盖把它们冲掉。"""
        try:
            stamp = os.path.getmtime(path)
        except OSError:
            return
        if stamp <= getattr(self, '_disk_cache_mtime', 0.0):
            return
        try:
            with open(path, encoding='utf-8') as fh:
                latest = json.load(fh)
        except Exception:
            return
        if not isinstance(latest, dict):
            return
        for kind, bucket in latest.items():
            if not isinstance(bucket, dict):
                continue
            mine = self._disk_cache.get(kind)
            if not isinstance(mine, dict):
                self._disk_cache[kind] = dict(bucket)
                continue
            for key, entry in bucket.items():
                current = mine.get(key)
                if isinstance(entry, dict) and (not isinstance(current, dict)
                                                or entry.get('t', 0) > current.get('t', 0)):
                    mine[key] = entry

    def _dc_refresh(self):
        """并入后台预取写入磁盘的新标题/封面（文件 mtime 变化时才重读）。"""
        if getattr(self, '_transient_cache', False):
            return
        path = self._cache_file()
        try:
            stamp = os.path.getmtime(path)
        except OSError:
            return
        if stamp <= getattr(self, '_disk_cache_mtime', 0.0):
            return
        try:
            with open(path, encoding='utf-8') as fh:
                obj = json.load(fh)
        except Exception:
            return
        if not isinstance(obj, dict):
            return
        with self._disk_cache_lock:
            self._disk_cache = obj
        self._disk_cache_mtime = stamp

    def _dc_merge(self, snapshot):
        """把临时工作实例新增的缓存条目合并进共享缓存文件（不覆盖更新的值）。"""
        path = self._cache_file()
        if not path or not isinstance(snapshot, dict):
            return False
        try:
            with _locked_state_path(path, timeout=2.0):
                latest = {}
                if os.path.isfile(path):
                    try:
                        with open(path, encoding='utf-8') as fh:
                            obj = json.load(fh)
                        if isinstance(obj, dict):
                            latest = obj
                    except Exception:
                        latest = {}
                changed = False
                for kind, bucket in snapshot.items():
                    if not isinstance(bucket, dict):
                        continue
                    target = latest.get(kind)
                    if not isinstance(target, dict):
                        target = latest[kind] = {}
                    for key, entry in bucket.items():
                        if not isinstance(entry, dict):
                            continue
                        current = target.get(key)
                        if (not isinstance(current, dict)
                                or entry.get('t', 0) > current.get('t', 0)):
                            target[key] = entry
                            changed = True
                if changed:
                    tmp = path + '.tmp'
                    with open(tmp, 'w', encoding='utf-8') as fh:
                        json.dump(latest, fh, ensure_ascii=False)
                    os.replace(tmp, path)
                return changed
        except Exception:
            return False

    def _cache_key(self, kind, key):
        """Keep private media/play results scoped to the account and proxy policy."""
        raw = str(key)
        if kind not in ('play', 'media', 'instant'):
            return raw
        identity = '\0'.join((self.token or '', self.proxy or ''))
        if not identity.strip('\0'):
            return raw
        digest = hashlib.sha256(identity.encode('utf-8', 'ignore')).hexdigest()[:16]
        return digest + '|' + raw

    @staticmethod
    def _unwrap_media_url(url):
        """Take the original direct link out of a local /play wrapper URL.

        WinBox wraps every PikPak link as /play?url=<encoded>&thread=N, so a
        raw query-key check on the wrapper can never see `expires`.
        """
        try:
            parsed = urllib.parse.urlsplit(str(url or ''))
            if parsed.scheme in ('http', 'https') and parsed.path in ('/play', '/play/segment.ts'):
                inner = urllib.parse.parse_qs(parsed.query).get('url') or []
                if inner:
                    return str(inner[0])
        except Exception:
            pass
        return str(url or '')

    @staticmethod
    def _signed_url_stale(url, signed_at=None):
        try:
            inner = Spider._unwrap_media_url(url)
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(inner).query)
            now = time.time()
            found_expiry = False
            for key in ('expires', 'expires_at', 'exp', 'expiry'):
                values = query.get(key) or query.get(key.upper())
                if values:
                    found_expiry = True
                    stamp = float(str(values[0]))
                    if stamp <= now + 30:
                        return True
            if found_expiry:
                return False
            # PikPak links often omit an explicit expiry. Trust a cached result
            # only inside a short window so continuous playback stops re-parsing
            # the same file (each miss costs 1-2.5s of dead air between episodes)
            # while genuinely stale signed links still get refreshed.
            if isinstance(signed_at, (int, float)):
                return signed_at + 300 <= now
            return True
        except Exception:
            return True

    def _save_state(self):
        if not self._state_path:
            return False
        try:
            with self._state_lock, _locked_state_path(self._state_path):
                try:
                    with open(self._state_path, 'r', encoding='utf-8-sig') as fh:
                        disk = json.load(fh)
                    if not isinstance(disk, dict):
                        disk = {}
                except (OSError, ValueError):
                    disk = {}
                baseline = self._state_baseline if isinstance(self._state_baseline, dict) else {}
                merged = dict(disk)
                for field, local in self._state.items():
                    previous = baseline.get(field)
                    if local == previous:
                        continue  # this instance has no change; keep the newest disk value
                    remote = disk.get(field)
                    if field in ('tg_channels', 'created') and isinstance(local, list):
                        before = previous if isinstance(previous, list) else []
                        current = list(local)
                        remote_list = list(remote) if isinstance(remote, list) else []
                        removed = [x for x in before if x not in current]
                        additions = [x for x in current if x not in before]
                        value = [x for x in remote_list if x not in removed]
                        for item in additions:
                            if item not in value:
                                value.append(item)
                        merged[field] = value[-200:] if field == 'created' else value
                    elif field == 'restore_pending' and isinstance(local, dict):
                        before = previous if isinstance(previous, dict) else {}
                        value = dict(remote) if isinstance(remote, dict) else {}
                        for key in set(before) | set(local):
                            if before.get(key) == local.get(key):
                                continue
                            if key in local:
                                value[key] = local[key]
                            else:
                                value.pop(key, None)
                        merged[field] = value
                    else:
                        merged[field] = local
                tmp_fd, tmp = tempfile.mkstemp(prefix='.pikpak-state-', suffix='.tmp',
                                               dir=os.path.dirname(self._state_path) or '.')
                try:
                    with os.fdopen(tmp_fd, 'w', encoding='utf-8') as fh:
                        json.dump(merged, fh, ensure_ascii=False)
                        fh.flush()
                        os.fsync(fh.fileno())
                    os.replace(tmp, self._state_path)
                finally:
                    if os.path.exists(tmp):
                        os.unlink(tmp)
                self._state = merged
                self._state_baseline = copy.deepcopy(merged)
            return True
        except Exception:
            return False

    def _forget_recent(self, indexes=None):
        recent = self._state.get('recent') or []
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

    def _remember(self, url, name, dir_id=None, dir_name=None):
        if not self.remember_recent or not url:
            return
        # 去重按「分享 ID」而不是完整 URL：同一个分享的根目录 / 子目录链接
        # （/s/<sid>、/s/<sid>/<fid>、/s/<sid>/<fid>/<fid2>）以前会各存一条，
        # 表现就是最近解析里同一资源重复、还出现两个文件夹卡片。
        sid, _pid = self._parse_share(url)
        my_key = sid or str(url)

        def _key(u):
            s2, _p2 = self._parse_share(str(u or ''))
            return s2 or str(u or '')

        old_list = [x for x in self._state.get('recent', []) if isinstance(x, dict)]
        old = next((x for x in old_list if _key(x.get('u')) == my_key), None)
        entry = {'u': url, 'n': name or '', 't': int(time.time())}
        if old:
            old_name = str(old.get('n') or '').strip()
            if old_name and not old_name.startswith('PikPak 分享') and old_name.lower() != 'pikpak':
                if not name or str(name).startswith('PikPak 分享'):
                    entry['n'] = old_name
            # 单链自动下钻的结果要留着：下次点「浏览目录」直接进最深层，少跑几次请求
            if dir_id:
                entry['dir'] = str(dir_id)
                entry['dn'] = str(dir_name or '')
            elif old.get('dir'):
                entry['dir'] = str(old.get('dir'))
                entry['dn'] = str(old.get('dn') or '')
            if old.get('last_play') and not dir_id:
                entry['last_play'] = old.get('last_play')
        if dir_id:
            entry['dir'] = str(dir_id)
            entry['dn'] = str(dir_name or '')
        recent = [x for x in old_list if _key(x.get('u')) != my_key]
        recent.insert(0, entry)
        self._state['recent'] = recent[:120]
        self._save_state()

    # ------------------------------------------------------------------ 分享解析
    @staticmethod
    def _parse_share(url):
        text = str(url or '').strip()
        match = _SHARE_ID_RE.search(text)
        if not match:
            return '', ''
        return match.group(1), (match.group(2) or '')

    @staticmethod
    def _share_pwd(text):
        raw = str(text or '')
        try:
            query = urllib.parse.parse_qs(urllib.parse.urlparse(raw).query)
            for key in ('pwd', 'pass_code', 'passcode', 'code'):
                if query.get(key):
                    return str(query[key][0]).strip()
        except Exception:
            pass
        match = re.search(r'(?:提取码|密码|passcode|pass_code)\s*[:：=]?\s*([A-Za-z0-9]{4,8})', raw, re.I)
        return match.group(1) if match else ''

    def _open_share(self, url):
        sid, pid = self._parse_share(url)
        if not sid:
            raise PikPakError('不是有效的 PikPak 分享链接：%s' % url)
        if pid and _BAD_FOLDER_IDS.get(pid, 0) > time.time():
            print('[pikpak] 链接里的目录 ID 已失效，直接回退根目录')
            pid = ''
        hit = self._share_cache.get(url)
        if hit and time.time() - hit[3] < 600 and hit[0] == sid:
            return hit[0], hit[1], hit[2]
        saved = self._dc_get('session', url, 1800)
        if isinstance(saved, list) and len(saved) >= 3 and saved[0] == sid:
            self._share_cache[url] = (saved[0], saved[1], saved[2], time.time())
            return saved[0], saved[1], saved[2]
        pwd = self._share_pwd(url)
        if pwd:
            # 带提取码：先用 /drive/v1/share 换取 pass_code_token，再走 detail。
            obj = self._api('/drive/v1/share',
                            {'share_id': sid, 'pass_code': pwd,
                             'thumbnail_size': 'SIZE_LARGE', 'limit': 100},
                            action='GET:/drive/v1/share')
            state = str(obj.get('share_status') or '')
            if state and state.upper() != 'OK':
                text = str(obj.get('share_status_text') or state)
                raise PikPakError('提取码校验失败（%s）：请检查提取码是否正确' % text)
            pct = str(obj.get('pass_code_token') or '')
            if not pct:
                raise PikPakError('提取码校验成功但没拿到 pass_code_token，请稍后重试')
            files = [f for f in (obj.get('files') or []) if isinstance(f, dict)]
            self._share_preview_pages[(sid, pid or '', pct)] = (time.time(), obj)
            if 'files' in obj and not pid and not obj.get('next_page_token'):
                self._files_cache[(sid, pid or '', pct)] = (time.time(), files[:self.max_files])
            self._share_cache[url] = (sid, pid, pct, time.time())
            self._dc_set('session', url, [sid, pid, pct])
            return sid, pid, pct
        # 大多数公开分享不需要先访问分享页；直接调 detail 能省 1.5~2s。
        # 需要提取码/风控的分享再回退去拿 passcode cookie。
        try:
            obj = self._share_page(sid, pid, '')
            files = [f for f in (obj.get('files') or []) if isinstance(f, dict)]
            if 'files' in obj and not pid and not obj.get('next_page_token'):
                self._files_cache[(sid, pid or '', '')] = (time.time(), files[:self.max_files])
            self._share_cache[url] = (sid, pid, '', time.time())
            self._dc_set('session', url, [sid, pid, ''])
            return sid, pid, ''
        except RegionBlocked:
            raise
        except PikPakError as exc:
            print('[pikpak] 直连 detail 失败，回退分享页取 cookie：%s' % str(exc)[:120])
        try:
            self.jar.clear()
        except Exception:
            pass
        self._req(url, headers={'Accept': 'text/html,application/xhtml+xml'})
        pct = ''
        for cookie in self.jar:
            if 'passcode_token' in cookie.name:
                pct = urllib.parse.unquote(cookie.value or '')
                if cookie.name.endswith('_' + sid):
                    break
        self._share_cache[url] = (sid, pid, pct, time.time())
        self._dc_set('session', url, [sid, pid, pct])
        return sid, pid, pct

    def _share_page(self, sid, pid, pct, page_token='', deadline=None):
        params = {
            'limit': 100,
            'thumbnail_size': 'SIZE_LARGE',
            'order': '3',
            'folders_first': 'true',
            'share_id': sid,
            'parent_id': pid,
            'pass_code_token': pct,
        }
        if page_token:
            params['page_token'] = page_token
        obj = self._api('/drive/v1/share/detail', params,
                        action='GET:/drive/v1/share/detail', deadline=deadline)
        state = str(obj.get('share_status') or '')
        if state and state.upper() != 'OK':
            text = str(obj.get('share_status_text') or state)
            if 'PROHIBITED' in state.upper() or '地区' in text:
                raise RegionBlocked('PikPak 分享接口在当前地区不可用（%s）。'
                                    '请配置 proxy 走代理后重试，例如 '
                                    '{"proxy":"http://127.0.0.1:7890"}' % text)
            if 'PASS_CODE' in state.upper() or 'PASSCODE' in state.upper():
                raise PikPakError('这个分享需要提取码（%s）：请在链接后加 ?pwd=xxxx '
                                  '再搜，例如 https://mypikpak.com/s/xxx?pwd=abcd' % text)
            raise PikPakError('PikPak 分享不可用：%s' % text)
        if not page_token:
            self._share_preview_pages[(sid, pid or '', pct or '')] = (time.time(), obj)
        return obj

    @staticmethod
    def _first_cover_thumbnail(files):
        """优先目录里的图片，其次视频；都没有时用第一个自带缩略图的条目。"""
        rows = [item for item in (files or []) if isinstance(item, dict)]
        for match in (_is_image, _is_video):
            for item in rows:
                if match(item):
                    thumb = str(item.get('thumbnail_link') or '').strip()
                    if thumb:
                        return thumb
        for item in rows:
            thumb = str(item.get('thumbnail_link') or '').strip()
            if thumb:
                return thumb
        return ''

    @staticmethod
    def _cover_folders(obj):
        return [str(item.get('id') or '') for item in (obj.get('files') or [])
                if isinstance(item, dict) and item.get('kind') == 'drive#folder'
                and str(item.get('id') or '')]

    def _share_first_image(self, url, deadline=None):
        url = str(url or '').strip()
        if not url or (deadline is not None and time.monotonic() >= deadline):
            return '', False
        hit = self._share_preview_cache.get(url)
        if hit and time.time() - hit[0] < 60:
            return hit[1], True
        try:
            sid, pid, pct = self._open_share(url)
            page_key = (sid, pid or '', pct or '')
            page_hit = self._share_preview_pages.get(page_key)
            if page_hit and time.time() - page_hit[0] < 60:
                obj = page_hit[1]
            else:
                obj = self._share_page(sid, pid, pct, deadline=deadline)
            thumb = self._first_cover_thumbnail(obj.get('files'))
            reads = 1
            seen_tokens = set()
            seen_folders = {pid or ''}
            folders = self._cover_folders(obj)
            next_token = str(obj.get('next_page_token') or '')
            confirmed = True
            # 最多读 3 页：先沿目录里的第一个（批）子目录往下找，根目录常只有壳文件夹。
            while not thumb and reads < 3:
                if deadline is not None and time.monotonic() >= deadline:
                    if folders or next_token:
                        confirmed = False
                    break
                if folders:
                    fid = folders.pop(0)
                    if not fid or fid in seen_folders:
                        continue
                    seen_folders.add(fid)
                    obj = self._share_page(sid, fid, pct, deadline=deadline)
                    reads += 1
                    folders = self._cover_folders(obj)
                    thumb = self._first_cover_thumbnail(obj.get('files'))
                    continue
                if next_token and next_token not in seen_tokens:
                    seen_tokens.add(next_token)
                    obj = self._share_page(sid, pid, pct, next_token, deadline=deadline)
                    reads += 1
                    folders = self._cover_folders(obj)
                    next_token = str(obj.get('next_page_token') or '')
                    thumb = self._first_cover_thumbnail(obj.get('files'))
                    continue
                break
            if not confirmed:
                return '', False
        except Exception as exc:
            # 超时/临时错误不缓存为“无封面”，下次翻页或刷新还能重试。
            print('[pikpak] 获取分享首图失败：%s' % str(exc)[:80])
            return '', False
        self._share_preview_cache[url] = (time.time(), thumb)
        return thumb, True

    def _share_files(self, sid, pid, pct, deadline=None):
        key = (sid, pid or '', pct or '')
        hit = self._files_cache.get(key)
        if hit and time.time() - hit[0] < 60:
            cached = hit[1]
            return cached if isinstance(cached, _PageItems) else _PageItems(cached)
        out = []
        token = ''
        seen_tokens = set()
        seen_ids = set()
        truncated = False
        for page in range(10):
            if deadline is not None and time.monotonic() >= deadline:
                truncated = True
                break
            try:
                obj = self._share_page(sid, pid, pct, token, deadline)
            except PikPakError:
                if out and deadline is not None and time.monotonic() >= deadline:
                    truncated = True
                    break
                raise
            files = obj.get('files') or []
            for item in files:
                if not isinstance(item, dict):
                    continue
                fid = str(item.get('id') or '')
                if fid and fid in seen_ids:
                    continue
                if fid:
                    seen_ids.add(fid)
                out.append(item)
            token = str(obj.get('next_page_token') or '')
            if not token:
                break
            if token in seen_tokens:
                truncated = True
                break
            seen_tokens.add(token)
            if len(out) >= self.max_files or page == 9:
                truncated = True
                break
        if len(out) > self.max_files:
            truncated = True
        result = _PageItems(out[:self.max_files], truncated)
        if not truncated:
            self._files_cache[key] = (time.time(), result)
        return result

    def _walk_share(self, sid, pid, pct, prefix='', depth=0, out=None, seen=None,
                    base_pid='', anc=None, deadline=None, state=None):
        out = [] if out is None else out
        seen = set() if seen is None else seen
        seen_videos = set()
        anc = list(anc or [])
        if state is None:
            state = {'folders': 0, 'truncated': False}
        if deadline is None:
            deadline = time.monotonic() + self.detail_budget
        queue = [(pid, prefix, anc, depth)]
        workers = 6
        while queue:
            if time.monotonic() >= deadline or state['folders'] >= self.max_folders or len(out) >= self.max_files:
                state['truncated'] = True
                break
            batch = []
            while queue and len(batch) < workers:
                item = queue.pop(0)
                key = item[0] or 'root'
                if key in seen:
                    continue
                seen.add(key)
                batch.append(item)
            if not batch:
                continue
            if len(batch) == 1:
                results = [(batch[0], self._share_files(sid, batch[0][0], pct, deadline))]
            else:
                results = []
                pool = ThreadPoolExecutor(max_workers=len(batch))
                futures = {pool.submit(self._share_files, sid, b[0], pct, deadline): b for b in batch}
                pending = set(futures)
                try:
                    while pending:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            state['truncated'] = True
                            break
                        done, pending = wait(pending, timeout=remaining, return_when=FIRST_COMPLETED)
                        if not done:
                            state['truncated'] = True
                            break
                        for fut in done:
                            try:
                                results.append((futures[fut], fut.result()))
                            except Exception as exc:
                                if time.monotonic() >= deadline:
                                    state['truncated'] = True
                                else:
                                    state['truncated'] = True
                                    print('[pikpak] 子目录读取失败：%s' % str(exc)[:100])
                finally:
                    for fut in pending:
                        fut.cancel()
                    pool.shutdown(wait=False, cancel_futures=True)
            # 按队列顺序处理结果，保证同一次展开的集顺序稳定（并发返回顺序不稳定）
            results.sort(key=lambda pair: batch.index(pair[0]))
            for (fid, pref, ancs, dep), files in results:
                if getattr(files, 'truncated', False):
                    state['truncated'] = True
                for item in files:
                    if len(out) >= self.max_files or time.monotonic() >= deadline:
                        state['truncated'] = True
                        break
                    name = str(item.get('name') or '').strip() or '未命名'
                    if item.get('kind') == 'drive#folder':
                        state['folders'] += 1
                        folder_id = str(item.get('id') or '')
                        if dep < self.max_depth and state['folders'] < self.max_folders:
                            queue.append((folder_id, pref + name + '/', ancs + ([folder_id] if folder_id else []), dep + 1))
                        else:
                            state['truncated'] = True
                    elif _is_video(item):
                        video_fid = str(item.get('id') or '')
                        if video_fid and video_fid in seen_videos:
                            continue
                        if video_fid:
                            seen_videos.add(video_fid)
                        out.append({
                            'name': pref + name,
                            'fid': video_fid,
                            'size': item.get('size') or 0,
                            'thumb': item.get('thumbnail_link') or '',
                            'anc': list(ancs),
                        })
            # truncated 只描述结果完整性，不能丢弃同批已读到的兄弟目录。
        return out

    def _share_files_safe(self, sid, target, pct, deadline=None):
        """按目录 id 取文件；该 id 失效（404）时回退到分享根目录。"""
        try:
            return self._share_files(sid, target, pct, deadline)
        except PikPakError as exc:
            if target and '不存在' in str(exc):
                print('[pikpak] 链接里的目录不可用，回退到分享根目录')
                return self._share_files(sid, '', pct, deadline)
            raise

    MAX_DIVE = 5

    def _share_dive(self, sid, target, pct, deadline=None):
        """单链自动下钻：当前目录只有一个文件夹、且没有其它文件，就直接进去，最多 5 层。

        不判断文件夹名（实测很多分享是「根 → 剧名 → 季 → 视频」的套娃）。
        出现多个文件夹、或目录里已经有视频/图片，就停下——免得跳过用户想选的那一层。
        返回 (最深可用目录 id, 该目录的文件列表, 下钻层数, 最深目录名)。
        """
        if deadline is None:
            deadline = time.monotonic() + self.detail_budget
        try:
            files = self._share_files(sid, target, pct, deadline)
        except PikPakError as exc:
            if target and '不存在' in str(exc):
                print('[pikpak] 目录 id 不可用，回退到分享根目录')
                _BAD_FOLDER_IDS[target] = time.time() + 3600
                target = ''
                files = self._share_files(sid, '', pct, deadline)
            else:
                raise
        hops = 0
        deep_name = ''
        while hops < self.MAX_DIVE:
            folders = [x for x in files if x.get('kind') == 'drive#folder']
            others = [x for x in files if x.get('kind') != 'drive#folder']
            if len(folders) != 1 or others or getattr(files, 'truncated', False):
                break
            inner = str(folders[0].get('id') or '')
            if not inner or inner == target:
                break
            try:
                inner_files = self._share_files(sid, inner, pct, deadline)
            except PikPakError as exc:
                print('[pikpak] 下钻中断：%s' % str(exc)[:100])
                break
            # 钻进去是空目录就退回：多半是「只有一层壳」，退了才看得见原来那个文件夹
            if not inner_files:
                break
            target = inner
            files = inner_files
            deep_name = str(folders[0].get('name') or '').strip() or deep_name
            hops += 1
        if hops:
            print('[pikpak] 单链下钻 %d 层 → %s' % (hops, deep_name or target))
        return target, files, hops, deep_name

    def _share_root_name(self, url, budget=12):
        """取分享根目录在 PikPak 里的真实名称（用于搜索结果标题）。"""
        deadline = time.monotonic() + budget
        try:
            sid, pid, pct = self._open_share(url)
            # URL 带 /<folderid> 时，先用 file_info 取这个目录本身的名字，
            # 否则会误取成它里面第一个子目录的名字
            if pid:
                try:
                    obj = self._api('/drive/v1/share/file_info',
                                    {'share_id': sid, 'file_id': pid, 'pass_code_token': pct},
                                    action='GET:/drive/v1/share/file_info')
                    info = obj.get('file_info') if isinstance(obj, dict) else None
                    nm = str((info or {}).get('name') or '').strip()
                    if nm and nm.lower() != 'pikpak':
                        return nm
                except Exception:
                    if pid:
                        _BAD_FOLDER_IDS[pid] = time.time() + 3600
            files = self._share_files_safe(sid, pid, pct, deadline)
            # 有些分享根目录只有一个叫 "PikPak" 的壳文件夹，往里再走一层
            if len(files) == 1 and files[0].get('kind') == 'drive#folder' and str(files[0].get('name') or '').strip().lower() == 'pikpak':
                inner_fid = str(files[0].get('id') or '')
                if inner_fid:
                    files = self._share_files(sid, inner_fid, pct, deadline)
            # 优先用根目录的文件夹名
            for item in files:
                if item.get('kind') != 'drive#folder':
                    continue
                name = str(item.get('name') or '').strip()
                if name and name.lower() != 'pikpak':
                    return name
            # 没有文件夹（多文件分享）：用第一个文件名，并标注总数量
            names = []
            for item in files:
                if not _is_video(item):
                    continue
                name = str(item.get('name') or '').strip()
                if name and name.lower() != 'pikpak':
                    names.append(name)
            if not names:
                for item in files:
                    name = str(item.get('name') or '').strip()
                    if name and name.lower() != 'pikpak':
                        names.append(name)
            if names:
                first = names[0]
                return first if len(names) == 1 else ('%s 等%d个' % (first, len(names)))
        except Exception as exc:
            print('[pikpak] 取分享名称失败：%s' % str(exc)[:80])
        return ''

    def _share_medias(self, sid, fid, pct):
        obj = self._api('/drive/v1/share/file_info',
                        {'share_id': sid, 'file_id': fid, 'pass_code_token': pct},
                        action='GET:/drive/v1/share/file_info')
        state = str(obj.get('share_status') or '')
        if state and state.upper() != 'OK':
            text = str(obj.get('share_status_text') or state)
            if 'PROHIBITED' in state.upper() or '地区' in text:
                raise RegionBlocked('PikPak 分享接口在当前地区不可用（%s）。'
                                    '请配置 proxy 走代理后重试。' % text)
            raise PikPakError('PikPak 分享不可用：%s' % text)
        info = obj.get('file_info') or {}
        medias = []
        direct = str(info.get('web_content_link') or '')
        if direct:
            medias.append({'name': '原画', 'url': direct})
        for media in info.get('medias') or []:
            link = (media or {}).get('link') or {}
            url = str(link.get('url') or '')
            if url:
                medias.append({'name': str(media.get('media_name') or '原画'), 'url': url})
        return medias

    # ------------------------------------------------------------------ 磁力秒存
    def _magnet_resolve(self, magnet, deadline=None):
        """查 PikPak 内容索引把磁力解析成虚拟文件树；未收录返回 None。"""
        link = str(magnet or '').strip()
        if not _magnet_info_hash(link):
            return None
        if not self.token:
            raise AuthRequired('未配置 PikPak Token，磁力秒存需要登录账号')
        body = {'urls': link, 'page_size': 500, 'thumbnail_type': 'FROM_HASH'}
        obj = self._api('/drive/v1/resource/list', method='POST', body=body,
                        action='POST:/drive/v1/resource/list', auth=True, deadline=deadline)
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
                raw_hash = str(meta.get('hash') or '').strip()
                gcid = raw_hash.upper() if re.fullmatch(r'[0-9a-fA-F]{40}', raw_hash) else ''
                try:
                    size = int(str(row.get('file_size') or '0').strip())
                except Exception:
                    size = 0
                files.append({'path': path, 'name': name, 'size': size, 'gcid': gcid,
                              'mime': str(meta.get('mime_type') or '').strip(),
                              'thumb': str(meta.get('thumbnail_link') or '').strip()})

        if single_root:
            collect(((top[0].get('dir') or {}).get('resources') or []), '')
        else:
            collect(top, '')
        if not files or not any(f['gcid'] for f in files):
            return None
        truncated = bool(listing.get('next_page_token'))
        return {'name': str(top[0].get('name') or '').strip(), 'files': files, 'truncated': truncated}

    def _magnet_instant_create(self, name, size, gcid, parent_id='', deadline=None):
        """凭 GCID 让 PikPak 把已有内容零传输链进网盘，返回新文件 ID。"""
        gcid = str(gcid or '').strip().upper()
        if not re.fullmatch(r'[0-9a-fA-F]{40}', gcid):
            raise PikPakError('秒存需要有效的 GCID')
        if not self.token:
            raise AuthRequired('未配置 PikPak Token，磁力秒存需要登录账号')
        try:
            size = int(size or 0)
        except Exception:
            size = 0
        key = self._cache_key('instant', '%s|%s|%s' % (gcid, size, parent_id or ''))
        cached = self._dc_get('instant', key, 7 * 86400)
        if isinstance(cached, str) and cached:
            return cached
        body = {
            'kind': 'drive#file',
            'name': str(name or '').strip() or gcid[:12],
            'size': str(int(size or 0)),
            'hash': gcid,
            'upload_type': 'UPLOAD_TYPE_RESUMABLE',
            'body': {'duration': '', 'width': '', 'height': ''},
            'objProvider': {'provider': 'UPLOAD_TYPE_UNKNOWN'},
        }
        if parent_id:
            body['parent_id'] = str(parent_id)
        obj = self._api('/drive/v1/files', method='POST', body=body,
                        action='POST:/drive/v1/files', auth=True, deadline=deadline)
        info = (obj.get('file') or {}) if isinstance(obj, dict) else {}
        fid = str(info.get('id') or '')
        phase = str(info.get('phase') or '')
        if phase != 'PHASE_TYPE_COMPLETE':
            if fid:
                try:
                    self._api('/drive/v1/files/' + fid, method='DELETE',
                              action='DELETE:/drive/v1/files', auth=True, deadline=deadline)
                except Exception as exc:
                    print('[pikpak] 清理未完成秒存节点失败：%s' % str(exc)[:80])
            raise PikPakError('PikPak 云端没有这份内容，无法秒存（阶段：%s）' % (phase or '未知'))
        if not fid:
            raise PikPakError('秒存完成但没有返回文件 ID')
        self._dc_set('instant', key, fid)
        return fid

    # ------------------------------------------------------------------ 账号 Token 兜底
    def _restore_share(self, sid, fid, pct, name='', anc=None, size=None):
        if not self.token:
            raise AuthRequired('未配置 PikPak Token')
        pending_key = str(sid) + '|' + str(fid)
        pending = (self._state.get('restore_pending') or {}).get(pending_key)
        if pending:
            raise PikPakError('上次转存已提交但结果未确认，请稍后在网盘中核对，避免重复转存')
        started = time.time()
        body = {
            'share_id': sid,
            'pass_code_token': pct,
            'file_ids': [fid],
            'params': {'trace_file_ids': fid},
            'ancestor_ids': [x for x in (anc or []) if x],
        }
        obj = self._api('/drive/v1/share/restore', method='POST', body=body,
                        action='POST:/drive/v1/share/restore', auth=True)
        if str(obj.get('share_status') or '') not in ('OK', ''):
            raise PikPakError('转存失败：%s' % (obj.get('share_status_text') or obj.get('share_status')))

        def response_ids(value):
            found = []
            if not isinstance(value, dict):
                return found
            for key in ('file_id', 'created_file_id', 'restored_file_id', 'target_file_id'):
                val = str(value.get(key) or '')
                if val and val != str(fid):
                    found.append(val)
            for key in ('file_ids', 'created_file_ids', 'restored_file_ids'):
                vals = value.get(key)
                if isinstance(vals, (list, tuple)):
                    found.extend(str(x) for x in vals if str(x) and str(x) != str(fid))
            for key in ('files', 'created_files', 'restored_files'):
                vals = value.get(key)
                if isinstance(vals, list):
                    for item in vals:
                        if isinstance(item, dict):
                            found.extend(response_ids(item))
            return list(dict.fromkeys(found))

        def finish(file_id):
            try:
                info = self._drive_file(file_id)
            except PikPakError:
                return ''
            url = self._drive_link(info)
            if not url:
                return ''
            self._state.setdefault('created', [])
            if file_id not in self._state['created']:
                self._state['created'] = (self._state['created'] + [file_id])[-200:]
            self._state.setdefault('restore_pending', {}).pop(pending_key, None)
            self._save_state()
            return url

        # Prefer the service's own restore result. A name is never used to choose
        # among unrelated files when the response did not identify the new item.
        for file_id in response_ids(obj):
            url = finish(file_id)
            if url:
                return url

        self._state.setdefault('restore_pending', {})[pending_key] = {
            'share_id': str(sid), 'source_file_id': str(fid),
            'submitted_at': started, 'name': str(name or ''),
            'size': size, 'ancestor_ids': [x for x in (anc or []) if x],
        }
        self._save_state()
        # Events can confirm a response that has no file id, but only when the
        # event is new and carries a concrete timestamp; old same-name files are
        # deliberately rejected.
        for _ in range(4):
            events = self._api('/drive/v1/events',
                               {'thumbnail_size': 'SIZE_MEDIUM', 'limit': 100},
                               action='GET:/drive/v1/events', auth=True)
            for event in events.get('events') or []:
                file_id = str(event.get('file_id') or '')
                if not file_id:
                    continue
                event_time = (event.get('create_time') or event.get('created_time') or
                              event.get('created_at') or event.get('event_time'))
                try:
                    if isinstance(event_time, str):
                        if event_time.strip().isdigit():
                            stamp = float(event_time)
                        else:
                            stamp = datetime.datetime.fromisoformat(event_time.replace('Z', '+00:00')).timestamp()
                    else:
                        stamp = float(event_time or 0)
                except Exception:
                    stamp = 0
                # An event without a usable timestamp cannot be associated
                # with this restore request safely.  In particular, do not
                # turn an old same-named file into the result of a new restore.
                if not stamp or stamp < started - 5:
                    continue
                if name and str(event.get('file_name') or '') != str(name):
                    continue
                if size is not None and event.get('size') not in (None, '', size):
                    continue
                url = finish(file_id)
                if url:
                    return url
            time.sleep(1.2)
        raise PikPakError('已转存但结果未能与本次请求准确关联；未重复提交，请稍后在网盘中核对')

    def _drive_file(self, fid):
        return self._api('/drive/v1/files/%s' % fid, {'usage': 'FETCH'},
                         action='GET:/drive/v1/files/%s' % fid, auth=True)

    @staticmethod
    def _drive_link(info):
        if not isinstance(info, dict):
            return ''
        url = str(info.get('web_content_link') or '')
        if url:
            return url
        links = info.get('links') or {}
        for key in ('application/octet-stream', 'video/mp4', 'video/x-matroska'):
            item = links.get(key) or {}
            if isinstance(item, dict) and item.get('url'):
                return str(item['url'])
        for item in links.values():
            if isinstance(item, dict) and item.get('url'):
                return str(item['url'])
        return ''

    # ------------------------------------------------------------------ 我的网盘
    def _drive_files(self, parent_id='', page_token='', deadline=None):
        params = {'limit': 100, 'parent_id': parent_id, 'thumbnail_size': 'SIZE_LARGE',
                  'order': '3', 'folders_first': 'true'}
        if page_token:
            params['page_token'] = page_token
        return self._api('/drive/v1/files', params, action='GET:/drive/v1/files',
                         auth=True, deadline=deadline)

    def _drive_list(self, parent_id='', deadline=None):
        out = []
        token = ''
        if deadline is None:
            deadline = time.monotonic() + self.detail_budget
        truncated = False
        for _ in range(6):
            if time.monotonic() >= deadline:
                truncated = True
                break
            try:
                obj = self._drive_files(parent_id, token, deadline)
            except PikPakError:
                if out and time.monotonic() >= deadline:
                    truncated = True
                    break
                raise
            out.extend([f for f in (obj.get('files') or []) if isinstance(f, dict)])
            token = str(obj.get('next_page_token') or '')
            if not token:
                break
            if len(out) >= self.max_files:
                truncated = True
                break
        else:
            truncated = bool(token)
        if len(out) > self.max_files:
            truncated = True
        return _PageItems(out[:self.max_files], truncated)

    def _drive_recent(self, limit=200):
        obj = self._api('/drive/v1/events', {'thumbnail_size': 'SIZE_MEDIUM', 'limit': limit},
                        action='GET:/drive/v1/events', auth=True)
        return [e for e in (obj.get('events') or []) if isinstance(e, dict)]

    # ------------------------------------------------------------------ TG 频道
    def _cache_path(self):
        base = getattr(self, '_state_path', '') or ''
        if not base:
            return ''
        return os.path.join(os.path.dirname(base), 'pikpak-tgcache.json')

    def _tg_cache_load(self):
        with self._tg_cache_lock:
            path = self._cache_path()
            if not path or not os.path.isfile(path):
                return {}
            try:
                with open(path, 'r', encoding='utf-8-sig') as fh:
                    obj = json.load(fh)
                return obj if isinstance(obj, dict) else {}
            except Exception:
                return {}

    def _tg_cache_save(self, cache):
        with self._tg_cache_lock:
            path = self._cache_path()
            if not path:
                return
            try:
                tmp = path + '.tmp'
                with open(tmp, 'w', encoding='utf-8') as fh:
                    json.dump(cache, fh, ensure_ascii=False)
                os.replace(tmp, path)
            except Exception:
                pass

    def _tg_cache_put(self, key, value):
        """Merge one entry into the latest cache snapshot under a lock."""
        with self._tg_cache_lock:
            cache = self._tg_cache_load()
            cache[key] = value
            self._tg_cache_save(cache)

    def _tg_fetch_page(self, channel, keyword='', before='', deadline=None):
        url = 'https://t.me/s/' + urllib.parse.quote(channel, safe='')
        params = {key: value for key, value in (('q', keyword), ('before', before)) if value}
        if params:
            url += '?' + urllib.parse.urlencode(params)
        try:
            status, _, raw, final = self._req(url, headers={'Accept': 'text/html'},
                                               timeout=self._request_timeout(deadline))
            if status != 200 or not raw:
                raise PikPakError('频道响应无效')
            final_path = urllib.parse.urlsplit(final or url).path
        except (PikPakError, ValueError):
            return '', self._info_item('暂时无法读取频道', '请检查网络后重试。')
        if '/s/' not in final_path and b'tgme_widget_message_wrap' not in raw:
            return '', self._info_item('频道没有公开预览，无法读取',
                                       '只能浏览 Telegram 的公开预览；也可以直接粘贴分享链接。')
        return raw.decode('utf-8', 'replace'), None

    def _tg_scan(self, channel, keyword='', pages=None, before='', deadline=None):
        pages = 1 if before else (pages or self.tg_pages)
        cache = self._tg_cache_load()
        key = 'search2|' + json.dumps([channel.lower(), keyword, pages, before], ensure_ascii=False)
        hit = cache.get(key)
        if isinstance(hit, dict) and (time.time() - hit.get('t', 0) < self.tg_cache_ttl):
            return list(hit['items'])
        out = {}
        complete = True
        for _ in range(pages):
            if deadline is not None and time.monotonic() >= deadline:
                complete = False
                break
            text, error = self._tg_fetch_page(channel, keyword, before, deadline=deadline)
            if error:
                # 部分页失败时仍返回已抓到的链接，但别缓存不完整的搜索结果。
                return list(out.values())
            for item in self._tg_parse(text, channel):
                out.setdefault(item['u'], item)
            before = _tg_older_cursor(text, channel, before)
            if not before:
                break
            if deadline is not None and time.monotonic() >= deadline:
                complete = False
                break
        items = list(out.values())
        if complete:
            self._tg_cache_put(key, {'t': time.time(), 'items': items})
        return items

    def _tg_parse(self, text, channel):
        parser = _TgPosts()
        parser.feed(text)
        out = {}
        for post in parser.posts:
            post_text = ''.join(post['text'])
            links = {}
            for url, label_parts in post['links']:
                url = _tg_with_code(url, post_text)
                label = ' '.join(''.join(label_parts).split())
                if url not in links or not links[url]:
                    links[url] = _clean_title(_TG_WEB_URL.sub('', label))
            missing = [url for url, label in links.items() if not label]
            local = _tg_local_titles(post['text'], len(missing), _clean_title, links.values())
            local_by_url = dict(zip(missing, local))
            caption = _TG_WEB_URL.sub(' ', post_text)
            caption = ' '.join(caption.split()).strip(' -|。；') if len(links) == 1 else ''
            caption = _TG_CODE_TEXT_RE.sub(' ', caption).strip()
            for url, label in links.items():
                sid = self._parse_share(url)[0]
                name = _better_title(label, caption, sid) or local_by_url.get(url, '')
                name = name or _tg_fallback_title(url)
                out.setdefault(url, {'u': url, 'n': name, 'p': post['pic'], 't': post['time'], 'ch': channel})
        return list(out.values())

    def _fans_cache_file(self):
        base = os.path.dirname(self._state_path) if self._state_path else tempfile.gettempdir()
        return os.path.join(base, 'pikpak-fans-cache.json.gz')

    def _fans_load(self, force=False):
        ttl = self._int(self.ext.get('fans_cache_ttl'), 300, 30, 86400)
        with _FANS_CACHE_LOCK:
            now = time.time()
            if not force and _FANS_CACHE['items'] and now - _FANS_CACHE['t'] < ttl:
                return _FANS_CACHE['items'], _FANS_CACHE['blocked']
            path = self._fans_cache_file()
            stale = None
            try:
                if os.path.isfile(path):
                    with gzip.open(path, 'rt', encoding='utf-8') as fh:
                        obj = json.load(fh)
                    if isinstance(obj, dict) and isinstance(obj.get('items'), list):
                        items = obj['items']
                        blocked = set(str(x) for x in (obj.get('blocked') or []) if isinstance(x, str) and x)
                        stale = (items, blocked)
                        if not force and now - float(obj.get('t') or 0) < ttl:
                            _FANS_CACHE.update(t=float(obj.get('t') or 0), items=items, blocked=blocked)
                            return items, blocked
            except Exception:
                pass
            try:
                data_url = _FANS_DATA_URL
                try:
                    hstatus, _hh, hdata, _hf = self._req(
                        _FANS_BASE_URL, headers={'Accept': 'text/html,*/*'},
                        timeout=min(self.timeout, 15))
                    if hstatus == 200:
                        version = re.search(r'data\.js\?v=([A-Za-z0-9._-]+)',
                                            hdata.decode('utf-8', 'replace'))
                        if version:
                            data_url = _FANS_DATA_URL + '?v=' + version.group(1)
                except Exception:
                    pass
                status, _headers, data, _final = self._req(
                    data_url, headers={'Accept': 'application/javascript,*/*'},
                    timeout=self._int(self.ext.get('fans_timeout'), 30, 10, 60))
                if status != 200:
                    raise PikPakError('目录接口 HTTP %s' % status)
                items = _fans_parse_catalog(data.decode('utf-8', 'replace'))
                if not items:
                    raise PikPakError('目录为空或格式变化')
                blocked = set()
                try:
                    bstatus, _bh, bdata, _bf = self._req(
                        _FANS_BLOCKED_URL, headers={'Accept': 'application/json'},
                        timeout=min(self.timeout, 12))
                    if bstatus == 200:
                        bobj = json.loads(bdata.decode('utf-8', 'replace'))
                        if isinstance(bobj, dict) and isinstance(bobj.get('blocked'), list):
                            blocked = set(str(x) for x in bobj['blocked'] if isinstance(x, str) and x)
                except Exception:
                    pass
                try:
                    tmp = path + '.tmp.%d.%d' % (os.getpid(), threading.get_ident())
                    with gzip.open(tmp, 'wt', encoding='utf-8', compresslevel=6) as fh:
                        json.dump({'t': now, 'items': items, 'blocked': sorted(blocked)}, fh,
                                  ensure_ascii=False, separators=(',', ':'))
                    os.replace(tmp, path)
                except Exception:
                    pass
                _FANS_CACHE.update(t=now, items=items, blocked=blocked)
                return items, blocked
            except Exception as exc:
                if stale:
                    return stale
                if _FANS_CACHE['items']:
                    return _FANS_CACHE['items'], _FANS_CACHE['blocked']
                raise PikPakError('PikPak Fans 目录读取失败：%s' % str(exc)[:120])

    @staticmethod
    def _fans_pick_url(item, blocked):
        urls = item.get('urls') or []
        for url in urls:
            sid = _fans_share_id(url)
            if sid and sid not in blocked:
                return url
        return urls[0] if urls else ''

    def _fans_page(self, page, extend):
        extend = extend if isinstance(extend, dict) else {}
        category = str(extend.get('category') or extend.get('cat') or 'all').strip().lower()
        if category not in _FANS_CATEGORY_LABELS:
            category = 'all'
        keyword = ' '.join(str(extend.get('keyword') or extend.get('wd') or '').split()).lower()
        tokens = [t for t in keyword.split(' ') if t]
        items, blocked = self._fans_load()
        now_ms = int(time.time() * 1000)
        matched = []
        for item in items:
            is_coll = bool(item.get('is_collection'))
            if category == 'collections':
                if not is_coll:
                    continue
            else:
                if is_coll:
                    continue
                if category == 'recent':
                    activity = int(item.get('activity') or 0)
                    age = now_ms - activity
                    if not (activity > 0 and 0 <= age < 7 * 24 * 3600 * 1000):
                        continue
                elif category != 'all' and item.get('category') != category:
                    continue
            if tokens:
                search = str(item.get('search') or '')
                if not all(tok in search for tok in tokens):
                    continue
            matched.append(item)
        if category == 'collections':
            matched.sort(key=lambda x: (int(x.get('order') or 999), -int(x.get('activity') or 0),
                                        int(x.get('index') or 0)))
        elif tokens:
            def match_pos(x):
                search = str(x.get('search') or '')
                positions = [search.find(tok) for tok in tokens]
                return min(p for p in positions if p >= 0) if all(p >= 0 for p in positions) else 1 << 30
            matched.sort(key=lambda x: (match_pos(x), -int(x.get('activity') or 0),
                                        int(x.get('index') or 0)))
        else:
            matched.sort(key=lambda x: (-int(x.get('activity') or 0), int(x.get('index') or 0)))
        size = 30 if MOBILE else 48
        total = len(matched)
        pages = max(1, (total + size - 1) // size)
        start = (page - 1) * size
        chunk = matched[start:start + size]
        out = []
        show_category = category in ('all', 'recent', 'collections') or bool(tokens)
        for item in chunk:
            url = self._fans_pick_url(item, blocked)
            if not url:
                continue
            name, meta = _fans_split_title(item)
            remarks = []
            if show_category:
                remarks.append(_FANS_CATEGORY_LABELS.get(item.get('category'),
                                                         item.get('category') or '分享'))
            if meta:
                remarks.append(meta)
            else:
                rel = _fans_relative_time(item.get('activity'), now_ms)
                if rel:
                    remarks.append(rel)
            out.append({
                'vod_id': 'n.' + _pack({'u': url, 'fid': ''}),
                'vod_name': name,
                'vod_pic': item.get('thumb') or '',
                'vod_tag': 'folder',
                'vod_remarks': ' · '.join(x for x in remarks if x) or 'PikPak 分享',
                'vod_content': '分享链接：%s' % url,
            })
        return {'page': page, 'pagecount': pages, 'limit': size, 'total': total, 'list': out}

    # ------------------------------------------------------------------ CatVod 接口
    def homeContent(self, filter):
        classes = []
        classes.append({'type_id': 'recent', 'type_name': '外部解析'})
        if self.ext.get('google_search', not MOBILE) is not False:
            classes.append({'type_id': 'google', 'type_name': 'Google 搜索', 'type_flag': 'winbox:search'})
        if _bool_setting(self.ext.get('piklive_search'), True):
            classes.append({'type_id': 'piklive_search', 'type_name': 'PikLive 搜索',
                            'type_flag': 'winbox:search'})
        if not MOBILE:
            classes.append({'type_id': 'pikpak_search', 'type_name': 'PikPak 搜索',
                            'type_flag': 'winbox:search'})
        classes.append({
            'type_id': 'pikpak_fans',
            'type_name': 'PikPak Fans',
            'type_flag': 'winbox:search',
            'filters': [{
                'key': 'category',
                'name': '资源分类',
                'value': [{'n': label, 'v': key} for key, label in _FANS_CATEGORY_OPTIONS],
            }],
        })
        classes.append({'type_id': 'csv', 'type_name': ('表格导入（CSV / TXT / xlsx）' if MOBILE else '表格导入（xls / xlsx / CSV）')})
        if self.sheet_url:
            classes.append({'type_id': 'sheet', 'type_name': '表格资源'})
        if self.token:
            classes.append({'type_id': 'mine', 'type_name': '我的网盘'})
        classes.append({'type_id': 'tg', 'type_name': 'TG 频道'})
        classes.append({'type_id': 'help', 'type_name': '使用说明'})
        return {'class': classes, 'filters': {}, 'list': []}

    def homeVideoContent(self):
        return {'list': []}

    def _magnet_index_rows(self, magnet):
        """磁力索引卡片点开后的文件列表；detailContent 与 categoryContent 共用。"""
        if not self.token:
            return [self._error_detail('未配置 PikPak Token，磁力秒存需要登录账号')]
        try:
            resolved = self._magnet_resolve(magnet)
        except PikPakError as exc:
            return [self._error_detail(str(exc))]
        if not resolved:
            return [self._error_detail('PikPak 内容索引没有收录这个磁力，无法秒存')]
        items = []
        for entry in resolved['files']:
            if not _is_video({'name': entry['path'], 'mime_type': entry['mime']}):
                continue
            if not entry['gcid']:
                items.append(self._info_item(
                    '未收录 · ' + entry['path'],
                    'PikPak 内容索引里没有这个文件的 GCID，无法秒存；'
                    '可改用「磁力（BT）播放」源。'))
                continue
            items.append({
                'vod_id': 'mi.' + _pack({'u': magnet, 'p': entry['path'],
                                         'n': entry['name'], 'sz': entry['size'],
                                         'g': entry['gcid'], 'm': entry['mime'],
                                         't': entry['thumb']}),
                'vod_name': entry['path'],
                'vod_pic': _img_url(entry['thumb']) if entry['thumb'] else '',
                'vod_remarks': _human_size(entry['size']),
                'vod_content': 'PikPak 磁力秒存 · 点开后零传输链入你的网盘并播放',
            })
        if resolved['truncated']:
            items.append(self._info_item('索引未读完', '本次只列出部分文件，可稍后重试。'))
        if not items:
            items.append(self._info_item('没有可秒存的视频',
                                         '内容索引里只有非视频或没有 GCID 的文件。'))
        return items

    def categoryContent(self, tid, pg, filter, extend):
        tid = str(tid or '')
        page = self._int(pg, 1, 1, 9999)
        try:
            if tid == 'pikpak_fans':
                return self._fans_page(page, extend or {})
            if tid == 'piklive_search':
                ext = extend if isinstance(extend, dict) else {}
                keyword = str(ext.get('keyword') or '').strip()[:160]
                if not keyword:
                    # 手机影视壳（如 MisaTV）没有 WinBox 的独立搜索输入页，点分类会以空
                    # extend 调 categoryContent。此时展示默认关键词结果，避免“站点没有内容”；
                    # 自定义关键词走底部全局搜索（searchContent 已并入 PikLive）。
                    if MOBILE and not ext.get('keyword'):
                        query = str(self.ext.get('piklive_home_query') or _PIKLIVE_DEFAULT_QUERY).strip()[:160]
                        query = query or _PIKLIVE_DEFAULT_QUERY
                        result = dict(self._piklive_search_page(query, page))
                        if page == 1:
                            guide = {
                                'vod_id': 'help.piklive',
                                'vod_name': '🔍 手机端请在底部「搜索」输入关键词（已接入 PikLive）',
                                'vod_pic': '', 'vod_tag': '',
                                'vod_remarks': '当前为默认关键词「%s」的结果' % query,
                                'vod_content': '点此查看说明；也可直接在 App 底部搜索框输入关键词，PikLive 结果会一起出现。',
                            }
                            result['list'] = [guide] + list(result.get('list') or [])
                            result['total'] = int(result.get('total') or 0) + 1
                            result['limit'] = int(result.get('limit') or 10) + 1
                        return result
                    return {'list': [], 'page': 1, 'pagecount': 1, 'limit': 10, 'total': 0}
                return self._piklive_search_page(keyword, page)
            if tid == 'google':
                if self.ext.get('google_search', not MOBILE) is False:
                    return self._page([], 1)
                keyword = str((extend or {}).get('keyword') or '').strip()[:160]
                if not keyword:
                    return {'list': [], 'page': 1, 'pagecount': 1, 'limit': 10}
                return self._google_search_page(keyword, page)
            if tid == 'pikpak_search':
                keyword = str((extend or {}).get('keyword') or '').strip()[:160]
                if not keyword:
                    return {'list': [], 'page': 1, 'pagecount': 1, 'limit': 10}
                items, errors = self._pikpak_keyword_items(keyword)
                if not items and errors:
                    print('[pikpak] 搜索未命中：%s' % '；'.join(errors[:3]))
                result = self._page(self._dedupe_search_items(items), page, _CSV_PAGE_SIZE)
                self._fill_folder_previews(result.get('list') or [], limit=_CSV_PAGE_SIZE)
                return result
            if tid.startswith('gs.'):
                data = _unpack(tid[3:])
                return self._google_search_page(str(data.get('q') or ''), int(data.get('pg') or 1))
            if tid.startswith('ps.'):
                data = _unpack(tid[3:])
                return self._piklive_search_page(str(data.get('q') or ''), int(data.get('pg') or 1))
            if tid.startswith('ga.'):
                return self._google_article_page(_unpack(tid[3:]))
            if tid.startswith('n.'):
                return self._share_browse(_unpack(tid[2:]), page)
            if tid.startswith('mg.'):
                return self._page(self._magnet_index_rows(
                    str(_unpack(tid[3:]).get('u') or '')), page)
            if tid == 'help':
                items = self._help_item()
                return self._page(items, page)
            if tid == 'sheet':
                items = self._sheet_items()
                if not items:
                    return self._page([self._info_item('表格没有可解析的链接',
                                                       '检查 ext 里 sheet_url 是否公开可读、sheet_gid 是否正确。')], page)
                return self._page(items, page)
            if tid == 'recent':
                recent = self._state.get('recent') or []
                head = [{
                    'vod_id': 'recent.manage',
                    'vod_name': '🗑 管理解析记录（单条删除 / 全选）',
                    'vod_pic': '', 'vod_tag': 'folder', 'vod_remarks': '%d 条' % len(recent),
                    'vod_content': '进入后可以单条删除，或一键全选删除全部记录。',
                }]
                items = head + self._recent_items()
                self._fill_folder_previews(items, limit=24, budget=6.0)
                return self._page(items, page)
            if tid.startswith('csvb.'):
                batch = self._csv_batch_by_id(tid[5:])
                if batch is None:
                    return self._page([self._info_item('这个分类已经不在了',
                                                       '可能已被清空，返回「CSV 导入」重新选择。')], page)
                items = self._csv_batch_items(batch)
                self._fill_folder_previews(items, limit=24, budget=6.0)
                return self._page(items, page)
            if tid == 'tg':
                return self._page(self._tg_home_items(), page)
            if tid == 'csv':
                items = self._csv_items(force_import=True)
                self._fill_folder_previews(items, limit=24, budget=6.0)
                return self._page(items, page)
            if tid == 'recent.manage':
                return self._page(self._manage_recent_items(), page)
            if tid == 'csv.manage':
                return self._page(self._manage_csv_items(), page)
            if tid == 'mine':
                if not self.token:
                    raise AuthRequired('未配置 PikPak Token')
                items = self._drive_items(self._drive_list(''), 'mine')
                if not items:
                    items = [self._info_item('网盘根目录没有视频', 'PikPak 根目录下没有可播放的视频或文件夹。')]
                return self._page(items, page)
            if tid.startswith('d.'):
                folder = tid[2:]
                obj = self._api('/drive/v1/files/%s' % folder, {'usage': 'FETCH'},
                                action='GET:/drive/v1/files/%s' % folder, auth=True)
                name = str(obj.get('name') or '文件夹')
                return self._page(self._drive_items(self._drive_list(folder), name), page)
            if tid.startswith('tg.'):
                channel = tid[3:]
                items, next_page = self._tg_items_paged(channel, page)
                # 手机端每次调用多为独立进程且无本地快代理，同步补首图/标题只会白等
                # 2~4 秒；桌面仍保留首图补全。手机端只展示 TG 自带缩略图。
                if not MOBILE:
                    # 已缓存首图整页直接命中；网络查询仍最多 12 张、最多等 2 秒。
                    # 本页后台预取仍在补图时只取缓存，不重复请求同一批分享（会加倍代理并发）。
                    busy = self._tg_prefetch_busy(channel, page)
                    self._fill_folder_previews(items, limit=0 if busy else 12, budget=2.0)
                # Telegram 只给下一页的游标，不给总页数；仅在确实还有下一页时多报一页。
                result = {'page': page, 'pagecount': page + int(next_page), 'limit': len(items),
                          'total': len(items), 'list': items}
                if next_page:
                    self._tg_schedule_prefetch(channel, page + 1)
                return result
        except PikPakError as exc:
            return self._page([self._error_item(str(exc))], page)
        return self._page([], page)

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
        try:
            if vid.startswith(('gs.', 'ga.', 'ps.')):
                return {'list': [self._info_item('返回列表后重试', '这是搜索结果或重试提示，请从列表中点开。')]}
            if vid.startswith('mg.'):
                data = _unpack(vid[3:])
                return {'list': self._magnet_index_rows(str(data.get('u') or ''))}
            if vid.startswith('mi.'):
                data = _unpack(vid[3:])
                fid = self._magnet_instant_create(
                    str(data.get('n') or data.get('p') or ''),
                    data.get('sz') or 0, str(data.get('g') or ''))
                return {'list': [self._drive_file_detail(fid)]}
            if vid == 'help':
                return {'list': [self._help_detail()]}
            if vid == 'help.piklive':
                return {'list': [{
                    'vod_id': 'help.piklive',
                    'vod_name': 'PikLive 搜索（手机端）',
                    'vod_pic': '',
                    'vod_remarks': '点底部搜索输入关键词',
                    'vod_content': (
                        '手机影视壳没有 WinBox 的独立搜索输入框，点「PikLive 搜索」分类会显示默认关键词的结果。\n\n'
                        '要搜任意关键词：回到 App 底部「搜索」框，输入关键词即可；本源已把 PikLive 结果并入全局搜索，'
                        '同时仍会搜索本地表格和已添加的 TG 频道。\n\n'
                        '默认关键词可在源 ext 里用 piklive_home_query 修改（默认 PikPak）。'
                    ),
                    'vod_play_from': '', 'vod_play_url': '',
                }]}
            if vid == 'help.tg':
                return {'list': [self._info_item(
                    '添加 TG 频道',
                    '1. 点底部「搜索」；\n'
                    '2. 粘贴 t.me/频道名 或 @频道名（也可以 tg:频道名）；\n'
                    '3. 回车，看到「已添加频道」即可；\n'
                    '4. 回首页 →「TG 频道」→ 点频道浏览。\n\n'
                    '只支持有公开预览的频道（浏览器打开 t.me/s/频道名 能看到内容）。'
                    ' 大陆网络需要代理才能访问 t.me。')]}
            if vid.startswith('help.tg.more.'):
                return {'list': [self._tg_more_item(vid[len('help.tg.more.'):])]}
            if vid.startswith('tg.del.'):
                name = vid[7:]
                saved = [str(x) for x in (self._state.get('tg_channels') or [])]
                if name in saved:
                    self._state['tg_channels'] = [x for x in saved if x != name]
                    self._save_state()
                    return {'list': [self._info_item('已移除频道 @%s' % name, '返回「TG 频道」查看。')]}
                if name in [str(x).lstrip('@') for x in (self.channels or [])]:
                    return {'list': [self._info_item(
                        '这个频道写在 ext 里',
                        '请到源配置的 channels 里删掉 @%s，脚本不会改你的源配置。' % name)]}
                return {'list': [self._info_item('频道不存在', '可能已经移除过了。')]}
            if vid == 'csv.reimport':
                got = self._import_csv()
                if got is None:
                    return {'list': [self._info_item('没有导入新的表格', '已保留上次导入的列表。')]}
                return {'list': [self._info_item('已导入 %d 条 PikPak 链接' % len(got),
                                                 '返回「CSV 导入」即可看到这些分享。')]}
            if vid == 'csv.clear':
                self._state['csv'] = []
                self._state['csv_batches'] = []
                self._state['csv_current'] = ''
                self._save_state()
                return {'list': [self._info_item('已清空全部导入', '所有表格分类都已删除。')]}
            if vid.startswith('csvbc.'):
                bid = vid[6:]
                kept = [b for b in self._csv_batches() if str(b.get('id')) != str(bid)]
                self._state['csv_batches'] = kept
                self._state['csv'] = (kept[0].get('items') or []) if kept else []
                self._state['csv_current'] = str(kept[0].get('id')) if kept else ''
                self._save_state()
                return {'list': [self._info_item('已清空这个分类', '其它分类不受影响。')]}
            if vid == 'csv.import_paste':
                paste = [it for it in (self._state.get('paste') or [])
                         if isinstance(it, dict) and str(it.get('u') or '').strip()]
                if not paste:
                    return {'list': [self._info_item('没有可导入的链接',
                                                     '先在搜索框里一次粘贴多个 PikPak 链接，识别出来后再点「导入全部」。')]}
                rows = self._state.get('csv') or []
                have = {str(r.get('u') or '') for r in rows if isinstance(r, dict)}
                added = 0
                for it in paste:
                    url = str(it.get('u') or '').strip()
                    if url in have:
                        continue
                    have.add(url)
                    rows.append({'u': url, 'n': str(it.get('n') or '')[:120]})
                    added += 1
                self._add_csv_batch(rows)
                self._state['paste'] = []
                self._save_state()
                return {'list': [self._info_item('已导入 %d 条（去重后新增 %d 条）' % (len(paste), added),
                                                 '返回「CSV 导入」即可看到这些分享。')]}
            if vid == 'help.paste':
                return {'list': [self._info_item(
                    '粘贴链接批量导入',
                    '1. 点底部「搜索」，在搜索框里一次粘贴多个 PikPak 链接（每行一个，'
                    '也可以整段复制带链接的文本）；\n'
                    '2. 搜出来每条链接都是一个分享文件夹；\n'
                    '3. 点结果顶部的「📌 导入全部 N 条到 CSV」，就保存到「CSV 导入」列表了，'
                    '下次直接打开就能看，不用再粘贴。')]}
            if vid == 'recent.manage':
                return {'list': self._manage_recent_items()}
            if vid == 'csv.manage':
                return {'list': self._manage_csv_items()}
            if vid == 'recent.del.all':
                n = self._forget_recent(None)
                return {'list': [self._info_item('已全选删除 %d 条记录' % n,
                                                 '「外部解析」记录已清空。')]}
            if vid.startswith('recent.del.'):
                idx = int(vid.rsplit('.', 1)[-1] or -1)
                n = self._forget_recent([idx])
                return {'list': [self._info_item('已删除 %d 条记录' % n,
                                                 '「外部解析」记录已更新。')]}
            if vid == 'csv.del.all':
                n = self._forget_csv(None)
                return {'list': [self._info_item('已全选删除 %d 条记录' % n,
                                                 '「CSV 导入」记录已清空。')]}
            if vid.startswith('csv.del.'):
                idx = int(vid.rsplit('.', 1)[-1] or -1)
                n = self._forget_csv([idx])
                return {'list': [self._info_item('已删除 %d 条记录' % n,
                                                 '「CSV 导入」记录已更新。')]}
            if vid.startswith('s.'):
                return {'list': [self._share_detail(_b64d(vid[2:]))]}
            if vid.startswith('fld.'):
                return {'list': [self._folder_detail(_unpack(vid[4:]))]}
            if vid.startswith('v.'):
                return {'list': [self._share_file_detail(_unpack(vid[2:]))]}
            if vid.startswith('i.'):
                return {'list': [self._share_image_detail(_unpack(vid[2:]))]}
            if vid.startswith('d.'):
                return {'list': [self._drive_folder_detail(vid[2:])]}
            if vid.startswith('f.'):
                return {'list': [self._drive_file_detail(vid[2:])]}
        except PikPakError as exc:
            return {'list': [self._error_detail(str(exc))]}
        except Exception as exc:
            return {'list': [self._error_detail('解析失败：%s' % exc)]}
        return {'list': []}

    def _google_fetch(self, keyword, page):
        return _google_cse_fetch(self, keyword, page)

    def _google_article_fetch(self, url):
        return _google_http(self, url, article=True)

    def _google_search_page(self, keyword, page):
        page = max(1, min(10, int(page)))
        key = str(self.ext.get('google_cx') or _GOOGLE_CSE_DEFAULT) + '|' + keyword + '|' + str(page)
        cached = self._dc_get('google-cse-v1', key, 1800)
        if isinstance(cached, dict):
            return cached
        try:
            result = self._google_fetch(keyword, page)
        except Exception:
            result = {'status': 'network'}
        status = result.get('status')
        if status != 'ok':
            label = {'verify': 'Google 要求验证，纯 PY 本次无法读取',
                     'javascript': 'Google 要求 JavaScript，纯 PY 本次无法读取',
                     'format': 'Google 搜索格式有变化，点此重试',
                     'timeout': 'Google 搜索超时，点此重试',
                     'invalid-config': 'Google 搜索配置无效，请检查 google_cx',
                     'pending': 'Google 页面格式暂不支持，点此重试'}.get(status, 'Google 搜索失败，点此重试')
            return {'list': [{'vod_id': 'gs.' + _pack({'q': keyword, 'pg': page}),
                             'vod_name': label, 'vod_tag': 'folder', 'vod_pic': '',
                             'vod_remarks': 'Google·' + str(status),
                             'vod_content': '本次搜索未成功，点击可重试。也可以在浏览器搜索后复制实际 PikPak 分享链接，粘贴到本源搜索框解析。'}],
                    'page': page, 'pagecount': page, 'limit': 10}
        items, seen = [], set()
        for row in (result.get('items') or [])[:30]:
            if not isinstance(row, dict):
                continue
            link = _google_share_url(row.get('url') or '')
            if link:
                ref = 'n.' + _pack({'u': link, 'fid': ''})
            elif _google_article_url(row.get('url') or ''):
                link = row['url']
                ref = 'ga.' + _pack({'u': link, 'n': str(row.get('title') or '')[:180]})
            else:
                continue
            identity = link.split('?', 1)[0]
            if identity in seen:
                continue
            seen.add(identity)
            items.append({'vod_id': ref, 'vod_name': str(row.get('title') or 'PikPak 分享')[:180],
                          'vod_tag': 'folder', 'vod_pic': '', 'vod_remarks': 'Google·' + urllib.parse.urlsplit(link).hostname,
                          'vod_content': str(row.get('snippet') or '')[:500] + '\n来源：' + link})
        value = {'list': items, 'page': page, 'pagecount': page + (1 if result.get('next') else 0), 'limit': 10}
        self._dc_set('google-cse-v1', key, value)
        return value

    def _piklive_fetch(self, keyword, page, budget=None):
        cx = str(self.ext.get('piklive_cx') or _PIKLIVE_CSE_DEFAULT)
        return _google_cse_fetch(self, keyword, page, cx=cx, referer=_PIKLIVE_REFERER, budget=budget)

    def _piklive_search_page(self, keyword, page, budget=None):
        keyword = str(keyword or '').strip()[:160]
        page = max(1, min(10, int(page)))
        if not keyword or not _bool_setting(self.ext.get('piklive_search'), True):
            return {'list': [], 'page': 1, 'pagecount': 1, 'limit': 10, 'total': 0}
        cx = str(self.ext.get('piklive_cx') or _PIKLIVE_CSE_DEFAULT)
        key = cx + '|' + keyword + '|' + str(page)
        cached = self._dc_get('piklive-cse-v1', key, 600)
        if isinstance(cached, dict):
            return cached
        try:
            result = self._piklive_fetch(keyword, page, budget=budget)
        except Exception:
            result = {'status': 'network'}
        status = str(result.get('status') or 'network')
        if status != 'ok':
            label = {
                'verify': 'PikLive 搜索服务要求验证，点此重试',
                'format': 'PikLive 搜索格式有变化，点此重试',
                'timeout': 'PikLive 搜索超时，点此重试',
                'invalid-config': 'PikLive 搜索配置无效，请检查 piklive_cx',
            }.get(status, 'PikLive 搜索失败，点此重试')
            return {'list': [{'vod_id': 'ps.' + _pack({'q': keyword, 'pg': page}),
                             'vod_name': label, 'vod_tag': 'folder', 'vod_pic': '',
                             'vod_remarks': 'PikLive·' + status,
                             'vod_content': '本次搜索未成功，点击可重试。结果链接会直接进入 PikPak 分享目录。'}],
                    'page': page, 'pagecount': page, 'limit': 10, 'total': 1}
        items, seen = [], set()
        for row in (result.get('items') or [])[:30]:
            if not isinstance(row, dict):
                continue
            link = _google_share_url(row.get('url') or '')
            if not link:
                continue
            identity = link.split('?', 1)[0]
            if identity in seen:
                continue
            seen.add(identity)
            sid = self._parse_share(link)[0]
            title = _clean_title(row.get('title') or '', sid) or ('PikLive 分享 ' + sid[:12])
            items.append({'vod_id': 'n.' + _pack({'u': link, 'fid': ''}),
                          'vod_name': title[:180], 'vod_tag': 'folder', 'vod_pic': '',
                          'vod_remarks': 'PikLive·' + (urllib.parse.urlsplit(link).hostname or 'PikPak'),
                          'vod_content': str(row.get('snippet') or '')[:500] + '\n来源：' + link})
        value = {'list': items, 'page': page,
                 'pagecount': page + int(bool(result.get('next')) and page < 10),
                 'limit': 10, 'total': len(items)}
        self._dc_set('piklive-cse-v1', key, value)
        return value

    def _google_article_page(self, data):
        url = str(data.get('u') or '')
        if not _google_article_url(url):
            return self._page([self._error_item('资源页地址无效')], 1)
        try:
            result = self._google_article_fetch(url)
        except Exception:
            result = {'status': 'network'}
        if result.get('status') != 'ok':
            return self._page([{'vod_id': 'ga.' + _pack(data), 'vod_tag': 'folder', 'vod_pic': '',
                                'vod_name': '资源页需要验证或仍在加载，完成后点此重试',
                                'vod_remarks': str(result.get('status') or 'network')}], 1)
        parser = _GoogleArticleLinks()
        parser.feed(str(result.get('html') or '')[:2000000])
        rows = parser.results()
        items = [{'vod_id': 'n.' + _pack({'u': row['url'], 'fid': ''}),
                  'vod_name': row['title'] or str(data.get('n') or 'PikPak 分享'),
                  'vod_tag': 'folder', 'vod_pic': '', 'vod_remarks': '资源页·PikPak 分享',
                  'vod_content': '分享链接：' + row['url']} for row in rows]
        return self._page(items or [self._error_item('这个资源页没有可识别的 PikPak 分享链接')], 1)

    def _search_result_key(self, item):
        """Use the share identity in result text to deduplicate CSV/TG hits."""
        content = str((item or {}).get('vod_content') or '')
        for match in re.finditer(_SHARE_LINK_RE, content, re.I):
            normalized = _normalize_share_link(match.group(0))
            sid, folder = self._parse_share(normalized)
            if sid:
                pwd = self._share_pwd(normalized) or self._share_pwd(content)
                return ('share', sid, folder, pwd)
        return ('vod', str((item or {}).get('vod_id') or ''))

    def _pikpak_keyword_items(self, keyword):
        """Search local CSV imports and configured Telegram channels."""
        items = self._csv_search_items(keyword)
        errors = []
        channels = self._all_channels()
        if not channels:
            return items, errors
        search_deadline = time.monotonic() + 3
        raw_tg = []
        workers = min(6, len(channels))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(self._tg_scan, channel, keyword): channel
                       for channel in channels}
            for future in futures:
                channel = futures[future]
                try:
                    raw_tg.extend(future.result())
                except Exception as exc:
                    # 单个频道失败不能丢掉 CSV 或其他频道的结果。
                    errors.append('%s：%s' % (channel, exc))
        if raw_tg:
            items.extend(self._tg_named_items(raw_tg, deadline=search_deadline))
        return items, errors

    def _dedupe_search_items(self, items):
        dedup = []
        seen = set()
        for item in items:
            result_key = self._search_result_key(item)
            if result_key in seen:
                continue
            seen.add(result_key)
            dedup.append(item)
        return dedup

    def _copy_worker_spider(self, timeout_cap=5, build_http=True):
        """Clone this spider for background work: own HTTP client, cookies, caches and locks.

        Keeps the cloned traffic/cookie state isolated so background prefetch never races
        the main instance. Builds the HTTP opener lazily when build_http=False.
        """
        reader = copy.copy(self)
        reader._cap = dict(self._cap)
        reader._cap_lock = threading.Lock()
        reader._share_cache = dict(self._share_cache)
        reader._files_cache = dict(self._files_cache)
        reader._share_preview_pages = dict(self._share_preview_pages)
        reader._share_preview_cache = dict(self._share_preview_cache)
        reader._request_local = threading.local()
        reader._disk_cache = {kind: dict(bucket) if isinstance(bucket, dict) else bucket
                              for kind, bucket in self._disk_cache.items()}
        reader._disk_cache_lock = threading.RLock()
        reader._tg_cache_lock = threading.RLock()
        reader._transient_cache = True
        reader.timeout = min(int(reader.timeout or timeout_cap), timeout_cap)
        cookies = [copy.copy(cookie) for cookie in self.jar]
        if build_http:
            reader._build_http()
            for cookie in cookies:
                reader.jar.set_cookie(copy.copy(cookie))
        else:
            reader.jar = http.cookiejar.CookieJar()
            reader.http = None
            reader._pending_cookies = cookies
        return reader

    def _start_worker_http(self, worker):
        if getattr(worker, 'http', None) is not None:
            return
        worker._build_http()
        for cookie in getattr(worker, '_pending_cookies', []) or []:
            worker.jar.set_cookie(copy.copy(cookie))
        worker._pending_cookies = []

    def _fill_folder_previews(self, items, limit=12, budget=8.0):
        """给缺自带封面的分享根卡片补目录首图；限制条目数、并发与整体耗时。"""
        groups = {}
        for item in items or []:
            if not isinstance(item, dict) or item.get('vod_tag') != 'folder' or item.get('vod_pic'):
                continue
            match = re.search(_SHARE_LINK_RE, str(item.get('vod_content') or ''), re.I)
            if not match:
                continue
            url = _normalize_share_link(match.group(0))
            # 仅给分享根卡片补首图；子目录链接由详情页自己处理。
            sid, folder_id = self._parse_share(url)
            if not url or not sid or folder_id:
                continue
            groups.setdefault(url, []).append(item)
        if not groups:
            return

        # limit 只约束网络查询数；已缓存（含后台预取写入）的首图不占名额，整页都填。
        pending = {}
        for url, group in groups.items():
            hit = self._share_preview_cache.get(url)
            thumb = hit[1] if hit and time.time() - hit[0] < 60 else None
            if thumb is None:
                cached = self._dc_get('share_cover', url, _SHARE_COVER_TTL)
                if isinstance(cached, str) and cached:
                    thumb = cached
                    self._share_preview_cache[url] = (time.time(), thumb)
                elif self._dc_get('share_cover_empty', url, _SHARE_COVER_EMPTY_TTL) is not None:
                    thumb = ''
                    self._share_preview_cache[url] = (time.time(), '')
                else:
                    if len(pending) < limit:
                        pending[url] = group
                    continue
            if thumb:
                for item in group:
                    item['vod_pic'] = thumb
        if not pending:
            return

        deadline = time.monotonic() + budget
        readers = threading.local()

        def resolve(url):
            if not hasattr(readers, 'spider'):
                readers.spider = self._copy_worker_spider(timeout_cap=4)
            readers.spider._request_local.deadline = deadline
            return readers.spider._share_first_image(url, deadline)

        with ThreadPoolExecutor(max_workers=min(6, len(pending))) as pool:
            futures = {pool.submit(resolve, url): (url, group)
                       for url, group in pending.items()}
            for future in as_completed(futures):
                url, group = futures[future]
                try:
                    thumb, confirmed = future.result()
                    thumb = str(thumb or '')
                except Exception as exc:
                    print('[pikpak] 列表首图读取失败：%s' % str(exc)[:80])
                    thumb, confirmed = '', False
                if not confirmed:
                    # 超时/临时失败不记“无封面”，下次翻页或刷新还会再试。
                    continue
                self._share_preview_cache[url] = (time.time(), thumb)
                if thumb:
                    self._dc_set('share_cover', url, thumb)
                    for item in group:
                        item['vod_pic'] = thumb
                else:
                    self._dc_set('share_cover_empty', url, 1)

    def searchContent(self, key, quick, pg='1'):
        text = str(key or '').strip()
        # PikPak App 的「分享码」写法：分享码：xxxx → 当分享链接处理
        code = re.search(r'分享码\s*[:：]?\s*([A-Za-z0-9_-]{12,32})', text)
        if code:
            text = 'https://mypikpak.com/s/' + code.group(1) + '\n' + text
        if not text:
            return {'list': [], 'page': 1, 'pagecount': 1, 'limit': 0, 'total': 0}
        _tg = _parse_tg_channel(text)
        if _tg:
            return self._page([self._add_tg_channel(_tg)], 1)
        ih = _magnet_info_hash(text)
        if ih:
            if not self.token:
                return self._page([self._info_item(
                    '磁力秒存需要配置 Token',
                    '在源 ext 里填 {"token":"Bearer ..."} 后，粘贴 magnet 链接即可查询 PikPak 内容索引并秒存播放。')], 1)
            try:
                resolved = self._magnet_resolve(text)
            except PikPakError as exc:
                return self._page([self._error_item(str(exc), '磁力秒存失败')], 1)
            if not resolved:
                return self._page([self._info_item(
                    'PikPak 内容索引没有收录这个磁力',
                    '无法秒存；可改用「磁力（BT）播放」源走边下边播。')], 1)
            videos = sum(1 for f in resolved['files']
                         if _is_video({'name': f['path'], 'mime_type': f['mime']}))
            return self._page([{
                'vod_id': 'mg.' + _pack({'u': text}),
                'vod_name': resolved['name'] or ('磁力 ' + ih[:8]),
                'vod_pic': (_img_url(resolved['files'][0]['thumb'])
                            if resolved['files'] and resolved['files'][0]['thumb'] else ''),
                'vod_tag': 'folder',
                'vod_remarks': '磁力秒存 · %d 个视频' % videos,
                'vod_content': ('PikPak 内容索引已收录 %d 个文件（%d 个视频）。'
                                '点开后选择具体视频秒存，只有被点开的文件会写入你的网盘。'
                                % (len(resolved['files']), videos))
                               + ('\n注意：索引分页未读完，列表可能不完整。' if resolved['truncated'] else ''),
            }], 1)
        page = self._int(pg, 1, 1, 9999)
        # 支持一次粘贴多条（比如在浏览器里 Ctrl+A / Ctrl+C 整页复制）
        all_links = re.findall(_SHARE_LINK_RE, text, re.I)
        uniq = []
        extra_pwd = self._share_pwd(text)
        for link in all_links:
            link = _normalize_share_link(link)
            if extra_pwd and 'pwd=' not in link:
                link += ('&' if '?' in link else '?') + 'pwd=' + extra_pwd
            if link not in uniq:
                uniq.append(link)
        if len(uniq) > 1:
            items = []
            items.append({'vod_id': 'csv.import_paste',
                          'vod_name': '📌 导入全部 %d 条到表格' % len(uniq),
                          'vod_pic': '', 'vod_tag': '',
                          'vod_remarks': '保存后在表格导入里看',
                          'vod_content': '把上面识别出的 %d 个 PikPak 分享全部保存到「表格导入」列表。' % len(uniq)})
            # 解析到的真实标题一起记下来，点「导入全部」后 CSV 列表直接显示
            # 真实标题，不再是「PikPak 分享 xxxx」。
            paste = []
            for link in uniq[:40]:
                name = self._share_root_name(link, budget=5) or ('PikPak 分享 ' + self._parse_share(link)[0][:8])
                paste.append({'u': link, 'n': name})
                items.append({'vod_id': 'n.' + _pack({'u': link, 'fid': ''}),
                              'vod_name': name, 'vod_pic': '', 'vod_tag': 'folder',
                              'vod_remarks': '分享文件夹', 'vod_content': '分享链接：%s' % link})
            self._state['paste'] = paste
            self._save_state()
            return self._page(items, page)
        find = re.search(_SHARE_LINK_RE, text, re.I)
        if not find:
            find = re.search(r'(?:mypikpak\.com|mypikpak\.net|pikpak\.me)/s/[A-Za-z0-9_/-]+', text)
        if find:
            url = _normalize_share_link(find.group(0))
            pwd = self._share_pwd(text)
            if pwd:
                sep = '&' if '?' in url else '?'
                if 'pwd=' not in url and 'pass_code=' not in url:
                    url = url + sep + 'pwd=' + urllib.parse.quote(pwd)
            real_name = self._share_root_name(url)
            title = real_name or ('PikPak 分享 ' + self._parse_share(url)[0][:8])
            item = {'vod_id': 'n.' + _pack({'u': url, 'fid': ''}),
                    'vod_name': title,
                    'vod_pic': '', 'vod_tag': 'folder', 'vod_remarks': '分享文件夹',
                    'vod_content': '分享链接：%s%s' % (url, ('\n提取码：' + pwd) if pwd else '')}
            return self._page([item], page)

        items = self._csv_search_items(text)
        errors = []
        channels = self._all_channels()
        if MOBILE:
            # 手机端没有 WinBox 的独立 PikLive 页面：把 PikLive 并入普通搜索，
            # 并让 PikLive 与各 TG 频道的扫描并发、各自受预算约束。
            scan_deadline = time.monotonic() + 3.5
            name_deadline = time.monotonic()

            def scan_one(channel):
                try:
                    return self._tg_scan(channel, text, deadline=scan_deadline)
                except Exception as exc:
                    errors.append('%s：%s' % (channel, exc))
                    return []

            def pik_one():
                if not _bool_setting(self.ext.get('piklive_search'), True):
                    return []
                try:
                    return self._piklive_search_page(text, page, budget=3.0).get('list') or []
                except Exception as exc:
                    errors.append('PikLive：%s' % exc)
                    return []

            tg_lists, pik_items = [], []
            workers = min(5, len(channels) + 1)
            with ThreadPoolExecutor(max_workers=workers) as pool:
                tg_futs = [pool.submit(scan_one, channel) for channel in channels]
                pik_fut = (pool.submit(pik_one)
                           if _bool_setting(self.ext.get('piklive_search'), True) else None)
                for future in tg_futs:
                    tg_lists.extend(future.result() or [])
                if pik_fut is not None:
                    pik_items = pik_fut.result() or []
            for raw in tg_lists:
                try:
                    items.append(self._tg_item(raw, name_deadline))
                except Exception:
                    items.append(self._tg_item_fallback(raw))
            for row in pik_items:
                if isinstance(row, dict) and str(row.get('vod_id') or '').startswith('n.'):
                    items.append(row)
        else:
            search_deadline = time.monotonic() + 3
            for channel in channels:
                try:
                    for it in self._tg_scan(channel, text):
                        items.append(self._tg_item(it, search_deadline))
                except PikPakError as exc:
                    errors.append('%s：%s' % (channel, exc))
        if self.token:
            try:
                kw = text.lower()
                for item in self._drive_list(''):
                    if kw in str(item.get('name') or '').lower():
                        items.append(self._drive_item(item))
                for event in self._drive_recent():
                    name = str(event.get('file_name') or '')
                    if name and kw in name.lower() and _is_video({'name': name}):
                        items.append({
                            'vod_id': 'f.' + str(event.get('file_id') or ''),
                            'vod_name': name, 'vod_pic': event.get('thumbnail_link') or '',
                            'vod_remarks': '我的网盘·最近', 'vod_content': '来自最近上传/转存',
                        })
            except PikPakError as exc:
                errors.append('我的网盘：%s' % exc)
        if items:
            dedup = []
            seen = set()
            for item in items:
                result_key = self._search_result_key(item)
                if result_key in seen:
                    continue
                seen.add(result_key)
                dedup.append(item)
            result = self._page(dedup, page, _CSV_PAGE_SIZE)
            if not MOBILE:
                self._fill_folder_previews(result.get('list') or [], limit=_CSV_PAGE_SIZE)
            return result
        # 聚合搜索时不要塞「提示卡片」，否则每个关键词都会多出一条无关结果；
        # 使用说明放在首页分类里。
        if errors:
            print('[pikpak] 搜索未命中：%s' % '；'.join(errors[:3]))
        return self._page([], page)

    def playerContent(self, flag, id, vipFlags):
        _trace('playerContent START')
        vid = str(id or '')
        # 图片条目/图片直链：播放器解不了图片（手机端 MisaTV 还会直接拦图床地址），
        # 给一条明确指引，别让用户看到"无法识别"。
        if vid.startswith('i.') or (vid.lower().startswith('http') and
                                    _is_image({'name': urllib.parse.urlparse(vid).path})):
            return {'parse': 0, 'playUrl': '', 'url': '', 'header': self._play_headers(),
                    'msg': '这是图片，不是视频：回到详情页点上方海报即可放大查看'}
        if len(vid) > 2 and vid[1] == '.':
            data = _unpack(vid[2:])
        else:
            data = _unpack(vid)
        try:
            if data.get('t') == 's':
                _trace('after unpack -> _play_share')
                self._remember_play(data)
                r = self._play_share(data, str(flag or ''))
                _trace('playerContent END url=%s' % ('yes' if r.get('url') else 'no'))
                return r
            if data.get('t') == 'd':
                return self._play_drive(data)
            if vid.startswith('v.'):
                return self._play_share(_unpack(vid[2:]), str(flag or ''))
            if vid.startswith('s.'):
                return self._play_share(_unpack(vid[2:]), str(flag or ''))
            if vid.startswith('f.'):
                return self._play_drive(_unpack(vid[2:]))
        except PikPakError as exc:
            return {'parse': 0, 'playUrl': '', 'url': '', 'header': self._play_headers(),
                    'msg': str(exc)}
        except Exception as exc:
            return {'parse': 0, 'playUrl': '', 'url': '', 'header': self._play_headers(),
                    'msg': '播放失败：%s' % exc}
        return {'parse': 0, 'playUrl': '', 'url': '', 'header': self._play_headers(),
                'msg': '无法识别的 PikPak 播放标识'}

    # ------------------------------------------------------------------ 列表构造
    def _page(self, items, page, size=None):
        # 单文件兼容两端：
        #   桌面 — 数据在 _walk_share/_share_files 阶段已全量取回，再切 40 只是把已有数据
        #          藏起来（用户看到「共 40 条」但点进去 118 集就是这个误会），所以用动态 page_size；
        #   手机 — 影视壳列表渲染大块数据会卡，固定 40 更稳。
        size = int(size or (40 if MOBILE else max(20, min(
            int(getattr(self, 'page_size', 800) or 800), 5000))))
        total = len(items)
        start = (page - 1) * size
        chunk = items[start:start + size]
        pages = max(1, (total + size - 1) // size)
        return {'page': page, 'pagecount': pages, 'limit': size,
                'total': total, 'list': chunk}

    def _fill_recent_names(self, budget=10.0, workers=8, limit=60):
        """给旧记录补上 PikPak 里的真实名称（并发 + 总超时），补到就写回。"""
        recent = self._state.get('recent') or []
        todo = []
        for entry in recent:
            if not isinstance(entry, dict):
                continue
            url = str(entry.get('u') or '')
            name = str(entry.get('n') or '')
            if not url:
                continue
            if name and not name.startswith('PikPak 分享') and name.strip().lower() != 'pikpak':
                continue
            todo.append(entry)
            if len(todo) >= limit:
                break
        if not todo:
            return
        deadline = time.monotonic() + budget
        changed = False
        try:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = {pool.submit(self._share_root_name, str(e.get('u') or ''), 5): e for e in todo}
                for fut in as_completed(futures, timeout=budget + 1):
                    if time.monotonic() > deadline:
                        break
                    entry = futures[fut]
                    try:
                        resolved = fut.result()
                    except Exception:
                        resolved = ''
                    if resolved and resolved != entry.get('n'):
                        entry['n'] = resolved
                        changed = True
        except Exception as exc:
            print('[pikpak] 补名称超时/失败：%s' % str(exc)[:80])
        if changed:
            self._save_state()

    @staticmethod
    def _read_xlsx_lines(path):
        """读 xlsx 的所有工作表，摊平成文本行；只标准库（zipfile + ElementTree）。

        手机端中继不可用时用它扫 Download 里的 .xlsx —— 与 TS 主进程那份口径一致：
        共享字符串 / 内联字符串 / 稀疏列（按单元格地址还原列位）/ 多工作表。
        真实 xlsx 带 OOXML 命名空间，有些工具导出的 XML 不带 —— 两种都认。
        任何一张表坏了只跳过那张，不让整份导入失败。
        """
        ns = '{http://schemas.openxmlformats.org/spreadsheetml/2006/main}'

        def q(root, tag):
            """按 root 自身是否带命名空间，返回合适的标签名。"""
            first = next(root.iter(), None)
            return ns + tag if (first is not None and str(first.tag).startswith('{')) else tag

        try:
            with zipfile.ZipFile(path) as z:
                names = z.namelist()
                sheets = [n for n in names if re.match(r'^xl/worksheets/sheet[^/]*\.xml$', n, re.I)]
                if not sheets:
                    return []
                shared = []
                if 'xl/sharedStrings.xml' in names:
                    sst = ET.fromstring(z.read('xl/sharedStrings.xml'))
                    for si in sst.findall(q(sst, 'si')):
                        shared.append(''.join((t.text or '') for t in si.iter(q(sst, 't'))))
                lines = []
                for name in sheets:
                    try:
                        root = ET.fromstring(z.read(name))
                    except Exception:
                        continue
                    # 超链接：单元格只有显示文字，真 URL 在 _rels/sheetN.xml.rels 里
                    hrefs = {}
                    rel_name = 'xl/worksheets/_rels/' + name.rsplit('/', 1)[-1] + '.rels'
                    if rel_name in names:
                        try:
                            rroot = ET.fromstring(z.read(rel_name))
                            rid2url = {}
                            for rel in rroot:
                                tgt = str(rel.get('Target') or '')
                                if tgt.startswith(('http://', 'https://')):
                                    rid2url[str(rel.get('Id') or '')] = tgt
                            for h in root.iter():
                                if str(h.tag).endswith('}hyperlink') or h.tag == 'hyperlink':
                                    rid = str(h.get('{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id') or h.get('r:id') or h.get('id') or '')
                                    ref = str(h.get('ref') or '').upper()
                                    if ref and rid in rid2url:
                                        hrefs[ref] = rid2url[rid]
                        except Exception:
                            pass
                    for row in root.iter(q(root, 'row')):
                        cells = {}
                        for c in row.findall(q(root, 'c')):
                            # 单元格地址 B12 → 列序号 1，避免空单元格把后面的列顶掉
                            m = re.match(r'([A-Za-z]+)', str(c.get('r') or ''))
                            idx = 0
                            if m:
                                for ch in m.group(1).upper():
                                    idx = idx * 26 + (ord(ch) - 64)
                                idx -= 1
                            typ = str(c.get('t') or '')
                            if typ == 's':
                                v = c.find(q(root, 'v'))
                                i = int(v.text) if (v is not None and (v.text or '').isdigit()) else -1
                                val = shared[i] if 0 <= i < len(shared) else ''
                            elif typ == 'inlineStr':
                                node = c.find(q(root, 'is'))
                                val = ''.join((t.text or '') for t in node.iter(q(root, 't'))) if node is not None else ''
                            else:
                                v = c.find(q(root, 'v'))
                                val = (v.text or '') if v is not None else ''
                            href = hrefs.get(str(c.get('r') or '').upper())
                            if href:
                                val = (val + '\t' + href) if val else href
                            cells[idx] = str(val)
                        if cells:
                            lines.append('\t'.join(cells.get(i, '') for i in range(max(cells) + 1)))
                return lines
        except Exception as exc:
            print('[pikpak] 读取 xlsx 失败：%s' % str(exc)[:100])
            return []

    def _csv_cap(self, rows):
        """按 ext.max_csv 截断单批；max_csv <= 0 表示不限制。"""
        cap = getattr(self, 'max_csv', 0) or 0
        if cap <= 0 or len(rows) <= cap:
            return rows
        print('[pikpak] CSV 超过上限 %d 条，已截断（ext.max_csv，0 = 不限制）' % cap)
        return rows[:cap]


    # ---- 旧标题迁移：不重新导入也能修复 TG / CSV 的缓存名 ----
    def _title_index(self):
        """Build a URL/ID -> usable title index from local data only."""
        by_url, by_sid = {}, {}

        def add(url, value):
            url = str(url or '').strip()
            sid = self._parse_share(url)[0]
            name = _clean_title(value, sid)
            if not url or not name:
                return
            for table, key in ((by_url, url), (by_sid, sid)):
                if not key:
                    continue
                old = table.get(key)
                if not old or _title_score(name, sid) > _title_score(old, sid):
                    table[key] = name

        for row in self._all_csv_rows():
            add(row.get('u'), row.get('n'))
        for key in ('csv', 'paste', 'recent'):
            for row in self._state.get(key) or []:
                if isinstance(row, dict):
                    add(row.get('u'), row.get('n'))
                    add(row.get('u'), row.get('dn'))
        for url, entry in (self._disk_cache.get('tg_title') or {}).items():
            if isinstance(entry, dict):
                add(url, entry.get('v'))
        cache = self._tg_cache_load()
        for key, entry in cache.items():
            if not isinstance(entry, dict):
                continue
            for row in entry.get('items') or []:
                if isinstance(row, dict):
                    add(row.get('u'), row.get('n'))
                    add(row.get('u'), row.get('vod_name'))
        return by_url, by_sid

    def _migrate_legacy_titles(self):
        """Clean stored CSV/TG titles in place and reuse valid local names."""
        state_changed = False
        all_rows = self._all_csv_rows() + list(self._state.get('csv') or []) + list(self._state.get('paste') or [])
        for row in all_rows:
            if not isinstance(row, dict):
                continue
            sid = self._parse_share(row.get('u'))[0]
            old = str(row.get('n') or '')
            clean = _clean_title(old, sid)
            if clean != old:
                row['n'] = clean
                state_changed = True
        for row in self._state.get('recent') or []:
            if not isinstance(row, dict):
                continue
            sid = self._parse_share(row.get('u'))[0]
            for field in ('n', 'dn'):
                old = str(row.get(field) or '')
                clean = _clean_title(old, sid)
                if clean != old:
                    row[field] = clean
                    state_changed = True

        by_url, by_sid = self._title_index()
        for row in all_rows:
            if not isinstance(row, dict) or _clean_title(row.get('n')):
                continue
            url = str(row.get('u') or '')
            sid = self._parse_share(url)[0]
            found = by_url.get(url) or by_sid.get(sid)
            if found:
                row['n'] = found
                state_changed = True

        cache_path = self._cache_path()
        tg_changed = False
        cache = {}
        if cache_path and os.path.isfile(cache_path):
            try:
                with open(cache_path, 'r', encoding='utf-8-sig') as fh:
                    loaded = json.load(fh)
                cache = loaded if isinstance(loaded, dict) else {}
            except Exception:
                cache = {}
        for key, entry in cache.items():
            if not isinstance(entry, dict):
                continue
            for row in entry.get('items') or []:
                if not isinstance(row, dict):
                    continue
                sid = self._parse_share(row.get('u') or row.get('vod_content'))[0]
                for field in ('n', 'vod_name'):
                    if field not in row:
                        continue
                    old = str(row.get(field) or '')
                    clean = _clean_title(old, sid)
                    if clean != old:
                        row[field] = clean
                        tg_changed = True
                if _clean_title(row.get('n') or row.get('vod_name')):
                    continue
                found = by_url.get(str(row.get('u') or '')) or by_sid.get(sid)
                if found:
                    if 'n' in row:
                        row['n'] = found
                    if 'vod_name' in row:
                        row['vod_name'] = found
                    tg_changed = True

        title_bucket = self._disk_cache.get('tg_title') or {}
        disk_changed = False
        for key, entry in list(title_bucket.items()):
            if not isinstance(entry, dict):
                continue
            sid = self._parse_share(key)[0]
            old = entry.get('v')
            clean = _clean_title(old, sid)
            if clean == old:
                continue
            if clean:
                entry['v'] = clean
            else:
                title_bucket.pop(key, None)
            disk_changed = True
        if state_changed:
            self._save_state()
        if disk_changed:
            self._dc_save_all()
        if tg_changed:
            self._tg_cache_save(cache)

    # ---- CSV 批次：每次导入一个独立分类 ----
    def _csv_batches(self):
        batches = self._state.get('csv_batches')
        if not isinstance(batches, list):
            batches = []
        batches = [b for b in batches if isinstance(b, dict) and isinstance(b.get('items'), list)]
        if not batches:
            legacy = self._state.get('csv')
            if isinstance(legacy, list) and legacy:
                batches = [{'id': 'b0', 'name': '历史导入', 't': 0, 'items': legacy}]
        return batches

    def _all_csv_rows(self):
        out = []
        for b in self._csv_batches():
            for row in b.get('items') or []:
                if isinstance(row, dict):
                    out.append(row)
        return out

    @staticmethod
    def _csv_sig(rows):
        return '|'.join(sorted(str(r.get('u') or '') for r in rows if isinstance(r, dict)))

    def _add_csv_batch(self, rows, name=''):
        """新增一批导入；同一份内容重复导入时更新原批次而不是再建一个。"""
        rows = [r for r in (rows or []) if isinstance(r, dict)]
        cap_rows = self._csv_cap(rows)
        batches = self._csv_batches()
        sig = self._csv_sig(cap_rows)
        label = (name or '').strip() or time.strftime('CSV %m-%d %H:%M')
        for b in batches:
            if self._csv_sig(b.get('items') or []) == sig:
                b['items'] = cap_rows
                b['name'] = label if name else (b.get('name') or label)
                b['t'] = int(time.time())
                self._state['csv_batches'] = batches
                self._state['csv_current'] = b.get('id')
                self._state['csv'] = cap_rows
                self._save_state()
                return cap_rows
        batch = {
            'id': 'b%d' % int(time.time() * 1000),
            'name': label,
            't': int(time.time()),
            'items': cap_rows,
        }
        batches.insert(0, batch)
        # 批次不设总量上限，但极端情况下避免状态文件无限膨胀
        self._state['csv_batches'] = batches[:200]
        self._state['csv_current'] = batch['id']
        self._state['csv'] = cap_rows
        self._save_state()
        return cap_rows

    def _csv_batch_by_id(self, bid):
        for b in self._csv_batches():
            if str(b.get('id')) == str(bid):
                return b
        return None

    def _csv_search_items(self, keyword):
        """Search all locally imported CSV batches without making network requests."""
        needle = str(keyword or '').strip().casefold()
        if not needle:
            return []
        items = []
        for batch in self._csv_batches():
            batch_name = str(batch.get('name') or '历史导入')
            batch_key = batch_name.casefold()
            for row in batch.get('items') or []:
                if not isinstance(row, dict):
                    continue
                title = str(row.get('n') or '')
                url = str(row.get('u') or '').strip()
                if not url:
                    continue
                if needle not in title.casefold() and needle not in url.casefold() and needle not in batch_key:
                    continue
                sid = self._parse_share(url)[0]
                name = _better_title(title, '', sid) or '未命名分享'
                items.append({'vod_id': 'n.' + _pack({'u': url, 'fid': row.get('dir', '')}),
                              'vod_name': name, 'vod_pic': '', 'vod_tag': 'folder',
                              'vod_remarks': '表格·' + batch_name,
                              'vod_content': '分享链接：%s' % url})
        return items

    def _csv_batch_items(self, batch):
        if not MOBILE:
            self._fill_csv_names(budget=6.0, workers=6, limit=24, batch=batch)
        items = [{
            'vod_id': 'csvbc.%s' % batch.get('id'),
            'vod_name': '🗑 清空本分类（%d 条）' % len(batch.get('items') or []),
            'vod_pic': '', 'vod_remarks': '只删这一批',
            'vod_content': '只清空「%s」这一批导入，其它批次不受影响。' % (batch.get('name') or 'CSV'),
        }]
        for row in batch.get('items') or []:
            if not isinstance(row, dict):
                continue
            url = str(row.get('u') or '')
            nm = _better_title(row.get('n'), '', self._parse_share(url)[0]) or '未命名分享'
            items.append({'vod_id': 'n.' + _pack({'u': url, 'fid': str(row.get('dir') or '')}),
                          'vod_name': nm, 'vod_pic': '', 'vod_tag': 'folder',
                          'vod_remarks': '表格', 'vod_content': '分享链接：%s' % url})
        return items

    def _import_csv(self):
        """先弹系统文件框选 CSV/TXT（中继 /import-csv，APK 的 LocalRelay 原生实现）；
        中继不可用时手机上退回扫 Download。"""
        if MOBILE:
            # 绕开 APK 文件选择器：它只认 csv/txt，选 xls 会 native 闪退。
            # 直接扫 Download，把表格文件放进去即可导入。
            return self._scan_download_tables()
        obj = None
        try:
            req = urllib.request.Request('http://127.0.0.1:9978/import-csv', headers={'Accept': 'application/json'})
            with urllib.request.urlopen(req, timeout=300) as resp:
                obj = json.loads(resp.read().decode('utf-8', 'ignore'))
        except Exception as exc:
            print('[pikpak] 导入 CSV 失败：%s' % str(exc)[:100])
        if isinstance(obj, dict) and obj.get('ok'):
            local_rows = []
            table_file = str(obj.get('file') or '')
            if table_file and not MOBILE:
                ext = os.path.splitext(table_file)[1].lower()
                try:
                    if ext in ('.csv', '.txt'):
                        with open(table_file, encoding='utf-8-sig', errors='ignore') as fh:
                            local_rows = _parse_table_lines(fh.read().splitlines())
                    elif ext == '.xlsx':
                        local_rows = _parse_table_lines(self._read_xlsx_lines(table_file))
                except Exception as exc:
                    print('[pikpak] 本地重读表格标题失败：%s' % str(exc)[:80])
            local_by_url = {str(r.get('u') or ''): str(r.get('n') or '')
                            for r in local_rows if isinstance(r, dict)}
            rows = []
            for it in obj.get('items') or []:
                url = str(it.get('u') or '').strip()
                if not url:
                    continue
                u = _normalize_share_link(url)
                # 提取码写在标题里（中继只回链接+标题）：补到链接上再存。
                if 'pwd=' not in u and 'pass_code=' not in u:
                    pwd = self._share_pwd(str(it.get('n') or ''))
                    if pwd:
                        u += ('&' if '?' in u else '?') + 'pwd=' + urllib.parse.quote(pwd)
                sid = self._parse_share(u)[0]
                local_name = local_by_url.get(u) or local_by_url.get(url)
                chosen = _better_title(local_name, it.get('n'), sid)
                rows.append({'u': u, 'n': chosen[:120]})
            self._add_csv_batch(rows)
            self._save_state()
            return rows
        if isinstance(obj, dict) and obj.get('error') == 'canceled':
            return None
        if isinstance(obj, dict) and obj.get('error'):
            print('[pikpak] 导入 CSV 返回错误：%s' % str(obj.get('error'))[:80])
        if not MOBILE:
            return None
        # 手机上中继不可用时：退回扫共享存储 Download 里的表格（xlsx / CSV / TXT）。

    def _fill_csv_names(self, budget=8.0, workers=6, limit=24, batch=None):
        """先用本地记录补名，仍缺的再按分享元数据并发补齐（总超时受控）。"""
        rows = list((batch or {}).get('items') or []) if batch is not None else self._all_csv_rows()
        by_url, by_sid = self._title_index()
        todo, changed = [], False
        for row in rows:
            if not isinstance(row, dict):
                continue
            url = str(row.get('u') or '')
            sid = self._parse_share(url)[0]
            if not url or _clean_title(row.get('n'), sid):
                continue
            found = _clean_title(by_url.get(url) or by_sid.get(sid), sid)
            if found:
                row['n'] = found
                changed = True
                continue
            todo.append(row)
            if len(todo) >= limit:
                break
        if not todo:
            if changed:
                self._save_state()
            return
        deadline = time.monotonic() + budget
        try:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = {pool.submit(self._share_root_name, str(r.get('u') or ''),
                                       max(1, min(6, deadline - time.monotonic()))): r for r in todo}
                for fut in as_completed(futures, timeout=budget + 1):
                    if time.monotonic() > deadline:
                        break
                    row = futures[fut]
                    sid = self._parse_share(row.get('u'))[0]
                    try:
                        resolved = _clean_title(fut.result(), sid)
                    except Exception:
                        resolved = ''
                    if resolved and resolved != row.get('n'):
                        row['n'] = resolved
                        changed = True
        except Exception as exc:
            print('[pikpak] CSV 补名称超时/失败：%s' % str(exc)[:80])
        if changed:
            self._save_state()

    def _csv_items(self, force_import=False):
        batches = self._csv_batches()
        if force_import and not batches:
            if self._import_csv():
                batches = self._csv_batches()
        total = sum(len(b.get('items') or []) for b in batches)
        items = [{
            'vod_id': 'csv.reimport',
            'vod_name': ('📂 导入新表格（CSV / TXT / xlsx）' if MOBILE else '📂 导入新表格（xls / xlsx / CSV）'),
            'vod_pic': '', 'vod_remarks': '已导入 %d 批 / %d 条' % (len(batches), total),
            'vod_content': '每次导入都会新建一个分类，不会覆盖之前导入的内容。',
        }, {
            'vod_id': 'help.paste',
            'vod_name': '📋 粘贴链接批量导入',
            'vod_pic': '', 'vod_remarks': '去搜索粘贴',
            'vod_content': '在搜索框里一次粘贴多个 PikPak 链接，会自动识别；点结果顶部的「导入全部」即可保存成一个新分类。',
        }]
        if not batches:
            items.append({'vod_id': 'help', 'vod_name': '还没有导入任何表格',
                          'vod_pic': '', 'vod_remarks': '点上面那行导入',
                          'vod_content': '表格（xls / xlsx / CSV）里只要有 mypikpak.com/s/... 这种链接就能识别；'
                                         '同行的其他列会被当作标题。'})
            return items
        for b in batches:
            cnt = len(b.get('items') or [])
            items.append({
                'vod_id': 'csvb.%s' % b.get('id'),
                'vod_name': '📁 %s' % (b.get('name') or ('表格导入（CSV / TXT / xlsx）' if MOBILE else '表格导入（xls / xlsx / CSV）')),
                'vod_pic': '', 'vod_tag': 'folder',
                'vod_remarks': '%d 条' % cnt,
                'vod_content': '这一批导入的 %d 条分享链接，进入可查看或单批清空。' % cnt,
            })
        items.append({
            'vod_id': 'csv.clear',
            'vod_name': '🗑 清空全部导入（%d 批 / %d 条）' % (len(batches), total),
            'vod_pic': '', 'vod_remarks': '点此清空',
            'vod_content': '清空所有批次；只想删一批就进对应分类里清空。',
        })
        return items

    def _upgrade_recent_play_ids(self):
        """用已有播放缓存批量回填历史条目的可播 ID（老记录没写 last_play 时兜底）。"""
        plays = self._disk_cache.get('play') or {}
        changed = False
        for entry in self._state.get('recent') or []:
            if not isinstance(entry, dict) or entry.get('last_play'):
                continue
            url = str(entry.get('u') or '')
            sid = self._parse_share(url)[0]
            if not sid:
                continue
            hit = None
            for key in plays:
                if str(key).startswith(sid + '|'):
                    hit = key
                    break
            if not hit:
                continue
            fid = str(hit).split('|')[1]
            entry['last_play'] = {'t': 's', 'u': url, 'sid': sid, 'anc': [],
                                  'fid': fid, 'n': str(entry.get('n') or ''), 'sz': 0}
            changed = True
        if changed:
            self._save_state()
            print('[pikpak] 已回填可播 ID')

    def _remember_play(self, data):
        """把可直播的剧集标识回写到解析记录，供历史页「继续播放」一键直达。"""
        url = str(data.get('u') or '')
        sid = self._parse_share(url)[0]
        if not url or not sid:
            print('[pikpak] 回写跳过：u=%r sid=%r' % (url[:40], sid))
            return
        for entry in self._state.get('recent') or []:
            if not isinstance(entry, dict):
                continue
            u2 = str(entry.get('u') or '')
            if u2 == url or self._parse_share(u2)[0] == sid:
                entry['last_play'] = dict(data)
                entry['last_at'] = time.time()
                self._save_state()
                return

    def _prefill_lock(self, ttl=900):
        """跨进程去重：常驻池里多个 Python 进程都会跑 init，只让第一个做预下钻。"""
        base = os.path.dirname(self._state_path or '') or '.'
        path = os.path.join(base, 'pikpak-prefill.lock')
        for _ in range(2):
            try:
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, str(int(time.time())).encode())
                os.close(fd)
                return True
            except FileExistsError:
                try:
                    if time.time() - os.path.getmtime(path) > ttl:
                        os.remove(path)
                        continue
                except Exception:
                    pass
                return False
            except Exception:
                return True
        return False

    def _prefill_recent_dirs(self, budget=90.0, workers=3, limit=40):
        """给老记录补上「单链下钻」的最深目录 id，下次点开就不用一层层点。

        目录结构不会变，算一次就能长期复用；结果写回 state，中途被打断也不丢。
        只在后台空闲时跑，压低并发，避免和播放抢带宽。
        单链不成立的（多层入口/直接有视频）也记个时间戳，30 天内不再重复请求。
        """
        now = time.time()
        todo = []
        for e in (self._state.get('recent') or [])[:limit]:
            if not isinstance(e, dict) or not e.get('u') or e.get('dir'):
                continue
            try:
                if now - float(e.get('dt') or 0) < 30 * 86400:
                    continue
                if now - float(e.get('df') or 0) < 6 * 3600:
                    continue
            except Exception:
                pass
            todo.append(e)
        if not todo:
            return 0
        lock = threading.Lock()
        hits = []
        tried = []
        fails = []

        def work(entry):
            url = str(entry.get('u') or '')
            try:
                sid, pid, pct = self._open_share(url)
                target, _files, hops, name = self._share_dive(sid, pid, pct)
            except Exception as exc:
                print('[pikpak] 预下钻失败 %s：%s' % (url[-12:], str(exc)[:80]))
                with lock:
                    fails.append(entry)
                return
            if hops and target:
                with lock:
                    hits.append((entry, target, name))
            else:
                with lock:
                    tried.append(entry)

        started = time.time()
        try:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = [pool.submit(work, e) for e in todo]
                for fut in as_completed(futures):
                    if time.time() - started > budget:
                        break
        except Exception as exc:
            print('[pikpak] 预下钻中断：%s' % str(exc)[:80])
        with self._state_lock:
            for entry, target, name in hits:
                entry['dir'] = target
                entry['dn'] = name or ''
                if name and (not entry.get('n') or str(entry.get('n')).startswith('PikPak 分享')):
                    entry['n'] = name
            for entry in tried:
                entry['dt'] = int(time.time())
            for entry in fails:
                entry['df'] = int(time.time())
            if hits or tried or fails:
                self._save_state()
        if hits:
            print('[pikpak] 已给 %d 条老记录补上直达目录（%d 条无需下钻）' % (len(hits), len(tried)))
        return len(hits)

    def _prefill_later(self, delay=12.0):
        if self._prefill_done:
            return
        self._prefill_done = True
        time.sleep(delay)
        if not self._prefill_lock():
            print('[pikpak] 预下钻已由其它常驻进程负责，跳过')
            return
        try:
            self._prefill_recent_dirs()
        except Exception as exc:
            print('[pikpak] 预下钻任务异常：%s' % str(exc)[:100])

    def _recent_items(self, quick=False):
        if not quick:
            try:
                self._fill_recent_names()
            except Exception:
                pass
        out = []
        for entry in self._state.get('recent', [])[:120]:
            url = str(entry.get('u') or '')
            if not url:
                continue
            name = str(entry.get('n') or '').strip()
            if not name or name.lower() == 'pikpak':
                name = _clean_title(entry.get('n'), self._parse_share(url)[0]) or '未命名分享'
            last = entry.get('last_play')
            # 单链下钻记住的最深目录：点「浏览目录」直接进去，少跑几次列表请求
            dir_id = str(entry.get('dir') or '')
            if isinstance(last, dict) and last.get('fid') and last.get('t') == 's':
                payload = dict(last)
                # 主卡片就是直播：历史页点一下直接进播放，不再先开目录/详情
                out.append({'vod_id': 's.' + _pack(payload), 'vod_name': name, 'vod_pic': '',
                            'vod_remarks': '续播 · ' + str(payload.get('n') or '')[:16],
                            'vod_content': '直接播放上次这一集；要看全部请点下面的「浏览目录」。'})
                out.append({'vod_id': 'n.' + _pack({'u': url, 'fid': dir_id}),
                            'vod_name': '📁 浏览目录：' + name[:36], 'vod_pic': '',
                            'vod_tag': 'folder', 'vod_remarks': '最近解析',
                            'vod_content': '分享链接：%s' % url})
            else:
                out.append({'vod_id': 'n.' + _pack({'u': url, 'fid': dir_id}), 'vod_name': name, 'vod_pic': '',
                            'vod_tag': 'folder', 'vod_remarks': '最近解析', 'vod_content': '分享链接：%s' % url})
        return out

    def homeVideoContent(self):
        """首页直接给最近解析，避免宿主走分类兜底（实测白白多花 4~5s）。"""
        try:
            items = self._recent_items(quick=True)[:40]
            self._fill_folder_previews(items, limit=24, budget=6.0)
            return {'list': items}
        except Exception:
            return {'list': []}

    def _help_item(self):
        return [{'vod_id': 'help', 'vod_name': 'PikPak 使用说明', 'vod_pic': '',
                 'vod_remarks': '先看这里', 'vod_content': '代理、Token、TG 频道怎么配'}]

    def _help_detail(self):
        return {'vod_id': 'help', 'vod_name': 'PikPak 使用说明', 'vod_pic': '',
                'vod_content': HELP_TEXT, 'vod_remarks': '点此阅读',
                'vod_play_from': '', 'vod_play_url': ''}

    def _info_item(self, name, message):
        return {'vod_id': 'help', 'vod_name': name, 'vod_pic': '',
                'vod_remarks': '点开看说明', 'vod_content': message}

    def _error_item(self, message, name='PikPak 提示'):
        return {'vod_id': 'help', 'vod_name': name, 'vod_pic': '',
                'vod_remarks': '点开看原因', 'vod_content': message}

    def _error_detail(self, message):
        return {'vod_id': 'help', 'vod_name': 'PikPak 解析失败', 'vod_pic': '',
                'vod_content': message, 'vod_remarks': '看说明',
                'vod_play_from': '', 'vod_play_url': ''}

    def _tg_share_name(self, url, deadline):
        sid, folder = self._parse_share(url)
        saved = self._dc_get('tg_title', url, _SHARE_TITLE_TTL)
        saved_name = _clean_title(saved, sid)
        if saved_name:
            if saved_name != saved:
                self._dc_set('tg_title', url, saved_name)
            return saved_name
        if isinstance(saved, str) and saved:
            # Old placeholder titles must not keep blocking a real-name lookup.
            bucket = self._disk_cache.get('tg_title') or {}
            bucket.pop(self._cache_key('tg_title', url), None)
            self._dc_save_all()
        if time.monotonic() >= deadline:
            return ''
        try:
            # 单条标题查询最多占用 4 秒，避免一个慢请求把整页名称拖到截止时间。
            deadline = min(deadline, time.monotonic() + 4)
            pwd = self._share_pwd(url)
            params = {'share_id': sid, 'limit': 100, 'thumbnail_size': 'SIZE_LARGE'}
            token = ''
            obj = None
            if pwd:
                # 与 _open_share 同口径：detail 直接带 pass_code 换 token，更稳也少一次往返。
                obj = self._api('/drive/v1/share/detail',
                                {**params, 'pass_code': pwd, 'pass_code_token': ''},
                                deadline=deadline)
                if str(obj.get('share_status') or 'OK').upper() != 'OK':
                    return ''
                token = str(obj.get('pass_code_token') or '')
                if not token:
                    return ''
                self._share_preview_pages[(sid, '', token)] = (time.time(), obj)
                self._share_cache[url] = (sid, '', token, time.time())
            if folder:
                info = self._api('/drive/v1/share/file_info',
                                 {'share_id': sid, 'file_id': folder, 'pass_code_token': token},
                                 deadline=deadline)
                name = str((info.get('file_info') or {}).get('name') or '').strip()
            else:
                if obj is None:
                    obj = self._api('/drive/v1/share/detail', params, deadline=deadline)
                    if str(obj.get('share_status') or 'OK').upper() != 'OK':
                        return ''
                    self._share_preview_pages[(sid, '', '')] = (time.time(), obj)
                    self._share_cache[url] = (sid, '', '', time.time())
                files = [f for f in (obj.get('files') or []) if isinstance(f, dict) and str(f.get('name') or '').strip()]
                # 隐藏默认 "PikPak" 壳目录时，优先用真实文件夹名；单文件分享用文件名。
                files = [f for f in files if str(f.get('name') or '').strip().lower() != 'pikpak'] or files
                folders = [f for f in files if f.get('kind') == 'drive#folder']
                if folders:
                    name = str(folders[0].get('name') or '').strip()
                else:
                    chosen = next((f for f in files if _is_video(f)), files[0] if files else {})
                    name = str(chosen.get('name') or '').strip()
                    if name and (len(files) > 1 or obj.get('next_page_token')):
                        name += ' 等'
            name = _clean_title(name, sid)
            if name:
                self._dc_set('tg_title', url, name)
            return name
        except (PikPakError, AttributeError, TypeError, ValueError):
            # 名称只是补充信息，不能因为接口报错或超时丢掉分享。
            return ''

    def _tg_named_items(self, items, deadline=None, budget=4):
        """并发补齐一页 TG 名称；超时只影响名称，不影响分享卡片。"""
        rows = list(items or [])
        if not rows:
            return []
        deadline = deadline if deadline is not None else time.monotonic() + budget
        # 手机端分页只做最快出列表：仅复用已缓存的真实标题，缺失时用文案/回退名，
        # 不再为每条分享串并行请求 PikPak 元数据（无代理时单页要等 2~4 秒）。
        if MOBILE:
            deadline = min(deadline, time.monotonic())
        # 每个分享都要走一次公开元数据接口；串行处理会让大页从第 4 条起
        # 进入 deadline 之后。限制 worker 数，避免一次打开频道时打爆接口。
        workers = min(10, len(rows))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(self._tg_item, item, deadline) for item in rows]
            out = []
            for item, future in zip(rows, futures):
                try:
                    out.append(future.result())
                except Exception:
                    # 名称是补充信息；即使某个 worker 出现未预期异常，
                    # 也必须保留原分享链接，不能让整页消失。
                    out.append(self._tg_item_fallback(item))
            return out

    def _tg_item_fallback(self, it):
        url = str(it.get('u') or '')
        sid = self._parse_share(url)[0]
        name = _better_title('', it.get('n'), sid) or _tg_fallback_title(url)
        return {'vod_id': 'n.' + _pack({'u': url, 'fid': ''}), 'vod_name': name,
                'vod_pic': it.get('p') or '', 'vod_tag': 'folder',
                'vod_remarks': 'TG·' + str(it.get('ch') or ''),
                'vod_content': '分享链接：%s' % url}

    def _tg_item(self, it, deadline):
        url = str(it.get('u') or '')
        sid = self._parse_share(url)[0]
        fallback_name = _tg_fallback_title(url)
        caption_name = _better_title('', it.get('n'), sid)
        caption_hint = '' if caption_name == fallback_name else caption_name
        try:
            cached_name = _clean_title(self._dc_get('tg_title', url, _SHARE_TITLE_TTL), sid)
            # Telegram 已给出可用标题时跳过 PikPak 元数据往返；这也是关键词搜索的快路径。
            real_name = cached_name or ('' if caption_hint else self._tg_share_name(url, deadline))
        except Exception:
            # 名称只是补充信息，不能因为单个接口/线程异常丢掉分享。
            real_name = ''
        name = (_better_title(real_name, caption_hint or it.get('n'), sid)
                or fallback_name)
        return {'vod_id': 'n.' + _pack({'u': url, 'fid': ''}), 'vod_name': name,
                'vod_pic': it.get('p') or '', 'vod_tag': 'folder',
                'vod_remarks': 'TG·' + str(it.get('ch') or ''),
                'vod_content': '分享链接：%s' % url}

    def _all_channels(self):
        """ext 里配的频道 + 本机添加的频道，去重保序。"""
        out = []
        for src in (self.channels or [], self._state.get('tg_channels') or []):
            for c in src:
                c = str(c or '').strip().lstrip('@')
                if c and c not in out:
                    out.append(c)
        return out

    def _add_tg_channel(self, name):
        name = str(name or '').strip().lstrip('@')
        if not name:
            return self._info_item('没识别到频道名', '粘贴 t.me/xxx 或 @xxx 再试一次。')
        if name in self._all_channels():
            return self._info_item('频道 @%s 已经在列表里了' % name,
                                   '返回首页 →「TG 频道」→ @%s 即可浏览。' % name)
        with self._state_lock:
            previous = self._state.get('tg_channels') or []
            self._state['tg_channels'] = previous + [name]
            if not self._save_state():
                self._state['tg_channels'] = previous
                item = self._info_item('无法保存 TG 频道', '请检查 PikPak 源的数据目录是否可写，再重新添加。')
                item['vod_id'] = 'tg.add.error'
                return item
        return self._info_item('已添加频道 @%s' % name,
                               '返回首页 →「TG 频道」→ 点 @%s 即可浏览它的公开分享。' % name)

    def _tg_home_items(self):
        chans = self._all_channels()
        items = [{
            'vod_id': 'help.tg',
            'vod_name': '➕ 添加 TG 频道',
            'vod_pic': '', 'vod_remarks': '去搜索框粘贴',
            'vod_content': '在底部「搜索」里粘贴 t.me/频道名 或 @频道名，回车即可添加。',
        }]
        for c in chans:
            items.append({'vod_id': 'tg.' + c, 'vod_name': '@' + c, 'vod_pic': '',
                          'vod_tag': 'folder', 'vod_remarks': 'TG 频道',
                          'vod_content': '浏览 @%s 公开预览里的 PikPak 分享。' % c})
        for c in chans:
            items.append({'vod_id': 'tg.del.' + c, 'vod_name': '🗑 删除 @' + c,
                          'vod_pic': '', 'vod_remarks': '点此移除',
                          'vod_content': '只移除本机添加的频道；写在 ext 里的需要去源配置改。'})
        if not chans:
            items.append({'vod_id': 'help', 'vod_name': '还没有添加任何 TG 频道',
                          'vod_pic': '', 'vod_remarks': '点上面那行看怎么加',
                          'vod_content': '只支持有公开预览（t.me/s/xxx）的频道；私密频道读不到。'})
        return items

    def _tg_items(self, channel):
        return self._tg_named_items(self._tg_scan(channel), budget=3)

    def _tg_items_paged(self, channel, page):
        """客户端页只交付新分享；跳过无新链接的预览页，保存下一次要读的游标。"""
        page = max(1, int(page or 1))
        self._tg_wait_prefetch(channel, page, cover_wait=2.0)
        self._dc_refresh()
        cache = self._tg_cache_load()
        prefix = 'page3|%s|' % channel.lower()
        ckey = prefix + str(page)
        hit = cache.get(ckey)
        if isinstance(hit, dict) and (time.time() - hit.get('t', 0) < self.tg_cache_ttl):
            return self._tg_page_items(hit)

        def drop_later():
            for key in list(cache):
                tail = key[len(prefix):] if key.startswith(prefix) else ''
                if tail.isdigit() and int(tail) > page:
                    del cache[key]

        def save_entry(items, next_cursor, queue=None):
            drop_later()
            entry = {'t': time.time(), 'items': list(items)[:_TG_PAGE_MAX], 'next': next_cursor}
            rest = list(queue or []) + list(items)[_TG_PAGE_MAX:]
            if rest:
                entry['queue'] = rest
            cache[ckey] = entry
            self._tg_cache_save(cache)
            return self._tg_page_items(entry)

        prev = cache.get(prefix + str(page - 1), {}) if page > 1 else {}
        if not isinstance(prev, dict):
            prev = {}
        queue = prev.get('queue') if isinstance(prev.get('queue'), list) else []
        if page > 1 and queue:
            return save_entry(queue, prev.get('next', ''))
        nxt = prev.get('next', '') if page > 1 else ''
        if page > 1 and not nxt:
            return [self._info_item('没有更多了 / 游标过期', '请从第 1 页开始浏览。')], False
        previous = {it['u'] for n in range(1, page)
                    for it in cache.get(prefix + str(n), {}).get('items', [])}
        items = []
        deadline = None
        # 首个请求沿用源超时；一次最多读四张预览页，额外扫描共用 8 秒预算。
        for hop in range(4):
            text, error = self._tg_fetch_page(channel, before=nxt, deadline=deadline)
            if error:
                if deadline is not None and time.monotonic() >= deadline:
                    break  # 本次预算结束，未读到的游标留给下一次请求。
                return [error], False  # 上游失败不写缓存，重试同页可以重用原游标。
            items = [it for it in self._tg_parse(text, channel) if it['u'] not in previous]
            nxt = _tg_older_cursor(text, channel, nxt)
            if items or not nxt:
                break
            if hop == 0:
                deadline = time.monotonic() + 8
            if time.monotonic() >= deadline:
                break
        return save_entry(items, nxt)

    def _tg_prefetch_key(self, channel, page):
        base = self._cache_path() or self._state_path or ''
        base = os.path.normcase(os.path.abspath(base)) if base else ''
        try:
            target = int(page)
        except (TypeError, ValueError):
            target = 0
        return base, str(channel or '').lower(), target

    def _tg_wait_prefetch(self, channel, page, timeout=None, cover_wait=None):
        """Wait for an in-process prefetch of this page so the real request reuses it.

        cover_wait=None 等预取全部完成；给定秒数时只等页面数据就绪，
        再最多等 cover_wait 秒首图（首图按批落盘，没等完的由同步补图兜底）。
        """
        if getattr(self, '_tg_prefetch_worker', False):
            return
        with _TG_PREFETCH_LOCK:
            entry = _TG_PREFETCH_INFLIGHT.get(self._tg_prefetch_key(channel, page))
        if not entry:
            return
        if cover_wait is None:
            entry['done'].wait(timeout)
            return
        entry.get('page', entry['done']).wait(timeout)
        entry['done'].wait(cover_wait)

    def _tg_prefetch_busy(self, channel, page):
        with _TG_PREFETCH_LOCK:
            entry = _TG_PREFETCH_INFLIGHT.get(self._tg_prefetch_key(channel, page))
        return bool(entry) and not entry['done'].is_set()

    def _tg_schedule_prefetch(self, channel, page):
        """Warm the next channel page after a response: raw TG page, titles and covers (one page lookahead)."""
        key = self._tg_prefetch_key(channel, page)
        if key[2] < 2 or not key[1]:
            return
        with _TG_PREFETCH_LOCK:
            running = _TG_PREFETCH_INFLIGHT.get(key)
            if running and not running['done'].is_set():
                return
            done = threading.Event()
            ready = threading.Event()
            _TG_PREFETCH_INFLIGHT[key] = {'done': done, 'page': ready, 't': time.time()}
        try:
            worker = self._copy_worker_spider(timeout_cap=5, build_http=False)
            worker._tg_prefetch_worker = True
            worker._tg_prefetch_ready = ready
            thread = threading.Thread(
                target=self._tg_prefetch_run,
                args=(worker, channel, key[2], key, done),
                name='pikpak-tg-prefetch',
                daemon=True)
            thread.start()
        except Exception:
            with _TG_PREFETCH_LOCK:
                if (_TG_PREFETCH_INFLIGHT.get(key) or {}).get('done') is done:
                    del _TG_PREFETCH_INFLIGHT[key]
            done.set()

    def _tg_prefetch_run(self, worker, channel, page, key, done):
        ready = getattr(worker, '_tg_prefetch_ready', None)
        try:
            self._start_worker_http(worker)
            items, _more = worker._tg_items_paged(channel, page)
            worker._dc_merge(worker._disk_cache)
            if ready is not None:
                ready.set()  # 页面与标题已落盘，真实请求不必再等首图。
            if (not MOBILE and items
                    and not any(str(item.get('vod_id') or '') == 'help' for item in items)):
                # 后台不阻塞界面：给足预算，让慢代理下整页首图也能在翻页前备好；
                # 按批合并落盘，用户提前翻页时已完成的首图立即可用。
                deadline = time.monotonic() + _TG_PREFETCH_COVER_BUDGET
                for start in range(0, len(items), 6):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    worker._fill_folder_previews(items[start:start + 6], limit=6, budget=remaining)
                    worker._dc_merge(worker._disk_cache)
        except Exception:
            pass
        finally:
            if ready is not None:
                ready.set()
            with _TG_PREFETCH_LOCK:
                if (_TG_PREFETCH_INFLIGHT.get(key) or {}).get('done') is done:
                    del _TG_PREFETCH_INFLIGHT[key]
            done.set()

    def _tg_page_items(self, entry):
        items, next_cursor = entry['items'], entry['next']
        more = bool(next_cursor) or bool(entry.get('queue'))
        if items:
            named = self._tg_named_items(items, budget=8)
            return named, more
        if next_cursor:
            return [self._tg_more_item(next_cursor)], True
        return [self._info_item('没有更多 PikPak 分享', '可返回频道列表，或直接粘贴分享链接。')], False

    def _tg_more_item(self, cursor):
        item = self._info_item('这批消息没有新分享，仍有更早消息', '继续浏览即可从当前游标读取。')
        # 瀑布流按 id 去重；不能把不同游标上的进度提示都伪装成同一条 help。
        item['vod_id'] = 'help.tg.more.' + cursor
        return item

    def _drive_item(self, item):
        name = str(item.get('name') or '未命名')
        fid = str(item.get('id') or '')
        kind = str(item.get('kind') or '')
        if kind == 'drive#folder':
            return {'vod_id': 'd.' + fid, 'vod_name': name, 'vod_pic': item.get('thumbnail_link') or '',
                    'vod_tag': 'folder', 'vod_remarks': '文件夹', 'vod_content': 'PikPak 文件夹'}
        return {'vod_id': 'f.' + fid, 'vod_name': name, 'vod_pic': item.get('thumbnail_link') or '',
                'vod_remarks': _human_size(item.get('size')), 'vod_content': 'PikPak 网盘文件'}

    def _drive_items(self, files, title=''):
        out = []
        for item in files:
            if item.get('kind') == 'drive#folder':
                out.append(self._drive_item(item))
            elif _is_video(item):
                out.append(self._drive_item(item))
        if getattr(files, 'truncated', False):
            out.append(self._info_item('还有网盘内容未显示',
                                       '本次读取已到达分页、max_files 或 detail_budget 上限。'
                                       '进入具体文件夹后可继续查看。'))
        return out

    # ------------------------------------------------------------------ 详情构造
    def _share_detail(self, url):
        sid, pid, pct = self._open_share(url)
        deadline = time.monotonic() + self.detail_budget
        root = self._share_files(sid, pid, pct, deadline)
        state = {'folders': 0, 'truncated': bool(getattr(root, 'truncated', False))}
        videos = self._walk_share(sid, pid, pct, base_pid=pid, deadline=deadline, state=state)
        if not videos:
            if state.get('truncated'):
                raise PikPakError('分享目录读取不完整，当前结果不能确认是否有视频。'
                                  '请进入具体子目录重试，或在 ext 里调整 '
                                  'detail_budget / max_depth / max_folders。')
            raise PikPakError('这个分享里没有视频文件（可能是空分享/需要提取码/已被取消）')
        videos.sort(key=lambda x: _natural_key(x['name']))
        title = ''
        if len(root) == 1 and root[0].get('kind') == 'drive#folder':
            title = str(root[0].get('name') or '')
        if not title or _is_generic_title(title, sid):
            title = _clean_title(self._share_root_name(url, budget=5), sid) or '未命名分享'
        pic = ''
        for item in root:
            if item.get('thumbnail_link'):
                pic = str(item['thumbnail_link'])
                break
        flags = ['原画']
        try:
            medias = self._share_medias(sid, videos[0]['fid'], pct)
            if medias:
                self._dc_set('media', sid + '|' + videos[0]['fid'], medias)
            names = []
            for media in medias:
                name = media.get('name') or '原画'
                if name not in names:
                    names.append(name)
            if names:
                flags = names
        except PikPakError:
            pass
        episodes = []
        # 同名文件（多个文件夹里都叫 1.mp4）时用相对路径，避免看起来一模一样
        bases = [v['name'].replace('\\', '/').rsplit('/', 1)[-1] for v in videos]
        dup = len(set(bases)) != len(bases)
        for video, base in zip(videos, bases):
            chain = ([pid] if pid else []) + list(video.get('anc') or [])
            payload = _pack({'t': 's', 'u': url, 'sid': sid, 'anc': chain,
                             'fid': video['fid'], 'sz': video.get('size'), 'n': video['name']})
            label = video['name'].replace('\\', '/') if dup else base
            label = label.replace('$', '＄').replace('#', '＃')
            episodes.append('%s$%s' % (label, payload))
        play_url = '$$$'.join('#'.join(episodes) for _ in flags)
        total = sum(int(v.get('size') or 0) for v in videos)
        content = ('类型：PikPak 分享\n视频：%d 个\n大小：%s\n链接：%s\n'
                   '提示：播放取的是 PikPak 直链，链接有时效；卡住就重新点一次播放。'
                   % (len(videos), _human_size(total), url))
        if self.proxy:
            content += '\n代理：已配置'
        incomplete = bool(state.get('truncated'))
        if incomplete:
            content += ('\n注意：分享目录读取不完整，本次列出 %d 个视频，不代表分享总数。'
                        '请进入具体子目录重试，或检查目录读取上限。' % len(videos))
        return_count = ('已列 %d 个视频' if incomplete else '%d 个视频') % len(videos)
        self._remember(url, title)
        return {'vod_id': 's.' + _b64e(url), 'vod_name': title, 'vod_pic': pic,
                'vod_content': content, 'vod_remarks': return_count,
                'vod_play_from': '$$$'.join(flags), 'vod_play_url': play_url}

    def _folder_detail(self, data):
        """把文件夹做成一个「节目」：默认只取本目录的直接视频，deep 时才递归子目录。"""
        url = str(data.get('u') or '')
        fid = str(data.get('fid') or '')
        folder_name = str(data.get('n') or '').strip() or '文件夹'
        if not url:
            raise PikPakError('文件夹参数缺失，请重新打开分享')
        sid, pid, pct = self._open_share(url)
        fid = fid or pid  # 可能为空 = 分享根目录
        deadline = time.monotonic() + self.detail_budget
        state = {'folders': 0, 'truncated': False}
        deep = bool(data.get('deep'))
        if deep:
            videos = self._walk_share(sid, fid, pct, base_pid=fid, deadline=deadline, state=state)
        else:
            # 只取本目录的直接视频：与列表里「共 N 条」的计数保持一致，
            # 子目录各自还有入口，摊平会把别的文件夹的视频全并进来
            videos = []
            files = self._share_files(sid, fid, pct, deadline)
            state['truncated'] = bool(getattr(files, 'truncated', False))
            for item in files:
                if item.get('kind') == 'drive#folder':
                    continue
                if not _is_video(item):
                    continue
                videos.append({'name': str(item.get('name') or '未命名'),
                               'fid': str(item.get('id') or ''),
                               'size': item.get('size') or 0,
                               'thumb': item.get('thumbnail_link') or '',
                               'anc': []})
                if len(videos) >= self.max_files:
                    break
        if not videos:
            if state.get('truncated'):
                return {'vod_id': 'fld.' + _pack({'u': url, 'fid': fid, 'n': folder_name}),
                        'vod_name': folder_name, 'vod_pic': '',
                        'vod_remarks': '读取不完整', 'vod_play_from': '',
                        'vod_content': '读取在目录/时间上限处停止，当前结果不能确认目录为空。\n'
                                       '请进入更具体的文件夹，或调大 max_files / max_depth / detail_budget。',
                        'vod_play_url': ''}
            imgs = []
            try:
                imgs = [f for f in self._share_files(sid, fid, pct, deadline) if _is_image(f)]
            except Exception:
                pass
            if imgs:
                return {'vod_id': 'fld.' + _pack({'u': url, 'fid': fid, 'n': folder_name}),
                        'vod_name': folder_name, 'vod_pic': str(imgs[0].get('thumbnail_link') or ''),
                        'vod_remarks': '%d 张图片' % len(imgs), 'vod_play_from': '',
                        'vod_content': '这个文件夹里是 %d 张图片，没有视频。\n'
                                       '回到上一层，点具体图片会自动打开连续浏览。' % len(imgs),
                        'vod_play_url': ''}
            return {'vod_id': 'fld.' + _pack({'u': url, 'fid': fid, 'n': folder_name}),
                    'vod_name': folder_name, 'vod_pic': '',
                    'vod_remarks': '没有视频', 'vod_play_from': '',
                    'vod_content': '这个目录（含子目录）里没有视频，只有图片或空目录。\n'
                                   '图片请回到列表里点具体图片，会自动打开连续浏览。',
                    'vod_play_url': ''}
        videos.sort(key=lambda x: _natural_key(x['name']))
        flags = ['原画']
        try:
            names = []
            for media in self._share_medias(sid, videos[0]['fid'], pct):
                name = media.get('name') or '原画'
                if name not in names:
                    names.append(name)
            if names:
                flags = names
        except PikPakError:
            pass
        bases = [v['name'].replace('\\', '/').rsplit('/', 1)[-1] for v in videos]
        dup = len(set(bases)) != len(bases)
        episodes = []
        for video, base in zip(videos, bases):
            chain = ([fid] if fid else []) + list(video.get('anc') or [])
            payload = _pack({'t': 's', 'u': url, 'sid': sid, 'anc': chain,
                             'fid': video['fid'], 'sz': video.get('size'), 'n': video['name']})
            label = video['name'].replace('\\', '/') if dup else base
            label = label.replace('$', '＄').replace('#', '＃')
            episodes.append('%s$%s' % (label, payload))
        play_url = '$$$'.join('#'.join(episodes) for _ in flags)
        total = sum(int(v.get('size') or 0) for v in videos)
        content = ('类型：PikPak 文件夹\n视频：%d 个（含子目录）\n大小：%s\n'
                   '支持连播：一集播完自动下一集。\n' % (len(videos), _human_size(total)))
        if state.get('truncated'):
            content += ('\n注意：目录较大，本次只列了前 %d 个视频；要更多请进入更下层目录。'
                        % len(videos))
        return {'vod_id': 'fld.' + _pack({'u': url, 'fid': fid, 'n': folder_name}),
                'vod_name': folder_name, 'vod_pic': videos[0].get('thumb') or '',
                'vod_content': content, 'vod_remarks': '%d 个视频' % len(videos),
                'vod_play_from': '$$$'.join(flags), 'vod_play_url': play_url}

    def _share_browse(self, data, page):
        url = str(data.get('u') or '')
        fid = str(data.get('fid') or '')
        if not url:
            return self._page([self._error_item('分享参数缺失，请重新粘贴链接搜索')], page)
        sid, pid, pct = self._open_share(url)
        deadline = time.monotonic() + self.detail_budget
        target, files, hops, deep_name = self._share_dive(sid, fid or pid, pct, deadline)
        self._remember(url, deep_name or ('PikPak 分享 ' + sid[:8]),
                       target if hops else None, deep_name)
        items = []
        self._last_folder_target = target
        dive_tip = ('已自动进入：' + deep_name[:20]) if hops and deep_name else ''
        direct_videos = [it for it in files if it.get('kind') != 'drive#folder' and _is_video(it)]
        sub_folders = [it for it in files if it.get('kind') == 'drive#folder']
        # 本目录：只收直接视频，跟列表里「共 N 条」的计数保持一致
        items.append({
            'vod_id': 'fld.' + _pack({'u': url, 'fid': target or '', 'deep': 0,
                                      'n': ('本文件夹' if (fid or hops) else '整个分享')}),
            'vod_name': '▶ 播放本文件夹（%d 集）' % len(direct_videos),
            'vod_pic': '', 'vod_remarks': dive_tip or '不含子目录',
            'vod_content': ('单链自动下钻了 %d 层，当前目录：%s。\n' % (hops, deep_name) if hops else '') +
                           '只排当前目录**直接包含**的 %d 个视频，播完自动下一集。\n'
                           '子文件夹不合并进来，各自有独立入口。' % len(direct_videos),
        })
        if sub_folders:
            items.append({
                'vod_id': 'fld.' + _pack({'u': url, 'fid': target or '', 'deep': 1,
                                          'n': ('本文件夹' if (fid or hops) else '整个分享')}),
                'vod_name': '▶ 播放整个文件夹（含 %d 个子目录）' % len(sub_folders),
                'vod_pic': '', 'vod_remarks': '递归合并',
                'vod_content': '把当前目录和它下面所有子目录的视频按顺序合并成一份剧集。\n'
                               '子目录多的时候集数会明显变多、打开也更慢，需要连播整季时再用。',
            })
        for it in files:
            _pre = (str(it.get('_parent') or '') + ' / ') if it.get('_parent') else ''
            if it.get('kind') == 'drive#folder':
                # 子文件夹保持独立入口（可继续往下进），连播放到文件夹内部的「播放整个文件夹」
                items.append({'vod_id': 'n.' + _pack({'u': url, 'fid': str(it.get('id') or '')}),
                              'vod_name': '📁 ' + _pre + str(it.get('name') or '文件夹'),
                              'vod_pic': it.get('thumbnail_link') or '',
                              'vod_tag': 'folder', 'vod_remarks': '文件夹',
                              'vod_content': 'PikPak 分享子文件夹'})
            elif _is_video(it):
                items.append({'vod_id': 'v.' + _pack({'u': url, 'fid': str(it.get('id') or ''),
                                                       'n': str(it.get('name') or ''),
                                                       'sz': int(it.get('size') or 0),
                                                       'pic': it.get('thumbnail_link') or '',
                                                       'anc': [str(it.get('id') or '')]}),
                              'vod_name': str(it.get('name') or '视频'),
                              'vod_pic': it.get('thumbnail_link') or '',
                              'vod_remarks': _human_size(it.get('size')),
                              'vod_content': 'PikPak 分享文件'})
            elif _is_image(it):
                ext = os.path.splitext(str(it.get('name') or ''))[1].lower().lstrip('.') or '图片'
                thumb = str(it.get('thumbnail_link') or '')
                items.append({'vod_id': 'i.' + _pack({'u': url, 'fid': str(it.get('id') or ''),
                                                      'n': str(it.get('name') or ''),
                                                      'sz': int(it.get('size') or 0),
                                                      'pdir': str(it.get('_parent_id') or target or ''),
                                                      'pic': thumb}),
                              'vod_name': str(it.get('name') or '图片'),
                              'vod_pic': ('http://127.0.0.1:9978/img?u=' +
                                          urllib.parse.quote(thumb, safe='') if thumb else ''),
                              'vod_remarks': '图片 · 画廊',
                              'vod_content': 'PikPak 图片文件，点开查看大图'})
        if getattr(files, 'truncated', False):
            items.append(self._info_item('还有内容未显示',
                                         '本次列表受目录分页、max_files 或 detail_budget 限制。'
                                         '进入具体文件夹后可继续查看。'))
        if not items:
            # 没视频时给出文件类型统计，便于判断是空目录 / 图片包 / 压缩包 / 快捷方式
            import collections as _collections
            exts = _collections.Counter()
            for f in files:
                if f.get('kind') == 'drive#folder':
                    exts['文件夹'] += 1
                else:
                    name = str(f.get('name') or '')
                    ext = os.path.splitext(name)[1].lower() or '(无扩展名)'
                    exts[ext] += 1
            summary = '、'.join('%s×%d' % (k, v) for k, v in exts.most_common(10)) or '空目录'
            return self._page([self._info_item(
                '这个文件夹里没有视频',
                '目录内容：%s。源只列出可播放的视频文件；'
                '.url 快捷方式 / 图片 / 压缩包等需要下载到电脑本地打开。' % summary)], page)
        return self._page(items, page)

    def _open_gallery(self, url, pdir, want_name):
        """把同目录的图片打包发给 Win-Box 的内置画廊（新窗口连续浏览）。"""
        if MOBILE:
            return  # 影视壳没有 Win-Box 画廊窗口
        def work():
            try:
                sid, pid, pct = self._open_share(url)
                files = self._share_files(sid, pdir or pid, pct, time.monotonic() + 15)
                imgs = [f for f in files if _is_image(f)]
                imgs.sort(key=lambda x: _natural_key(str(x.get('name') or '')))
                imgs = imgs[:80]
                results = {}

                def fetch(item):
                    fid = str(item.get('id') or '')
                    # 分享里的 download 直链要鉴权（直接 GET 会 403），缩略图才可匿名访问
                    link = str(item.get('thumbnail_link') or '')
                    return fid, link

                with ThreadPoolExecutor(max_workers=6) as pool:
                    for fid, link in pool.map(fetch, imgs):
                        results[fid] = link
                out = []
                for item in imgs:
                    link = results.get(str(item.get('id') or '')) or ''
                    if not link:
                        continue
                    thumb = str(item.get('thumbnail_link') or link)
                    out.append({
                        'n': str(item.get('name') or ''),
                        'u': _img_url(link),
                        't': _img_url(thumb),
                    })
                if not out:
                    return
                start = 0
                for i, x in enumerate(out):
                    if x['n'] == want_name:
                        start = i
                        break
                body = json.dumps({'title': want_name or '', 'imgs': out, 'start': start}).encode('utf-8')
                req = urllib.request.Request('http://127.0.0.1:9978/galleryopen', data=body,
                                             headers={'Content-Type': 'application/json'})
                urllib.request.urlopen(req, timeout=15).read()
            except Exception as exc:
                print('[pikpak] 打开图片浏览器失败：%s' % str(exc)[:100])

        threading.Thread(target=work, daemon=True).start()

    def _share_image_detail(self, data):
        url = str(data.get('u') or '')
        fid = str(data.get('fid') or '')
        name = str(data.get('n') or '') or 'PikPak 图片'
        size = int(data.get('sz') or 0)
        ext = os.path.splitext(name)[1].lower().lstrip('.') or 'img'
        sid, pid, pct = self._open_share(url)
        direct = ''
        try:
            for m in self._share_medias(sid, fid, pct):
                cand = str(m.get('url') or '')
                if cand:
                    direct = cand
                    break
        except PikPakError:
            pass
        thumb = str(data.get('pic') or '')
        self._open_gallery(url, str(data.get('pdir') or ''), name)
        # 同目录图片列表：做成「图片」线路的剧集，手机上点开进画廊连续看。
        # 注意：分享里的 web_content_link（原图）要鉴权，直接 GET 会 403，
        # 只有 thumbnail_link 能匿名访问（桌面版画廊也是只用缩略图），所以
        # 剧集地址一律用缩略图，不再逐张调 file_info 取原图（还更快）。
        # 列表本身走 _share_files 的 60 秒缓存，不额外多花一次列表请求。
        episodes = []
        try:
            pdir = str(data.get('pdir') or '') or pid
            files = self._share_files_safe(sid, pdir, pct)
            imgs = [f for f in files if _is_image(f)]
            imgs.sort(key=lambda x: _natural_key(str(x.get('name') or '')))
            # 上限跟随列表上限（默认 300）；原先写死 40，110+ 张的图集只能翻到前 40 张。
            imgs = imgs[:self.max_files]
            for item in imgs:
                iname = str(item.get('name') or '') or '图片'
                link = str(item.get('thumbnail_link') or '')
                if not link:
                    continue
                label = iname.replace('$', '＄').replace('#', '＃')
                episodes.append('%s$%s' % (label, link))
        except Exception as exc:
            print('[pikpak] 同目录图片列表失败：%s' % str(exc)[:100])
        # 兜底：列表取不到也至少能看当前这一张（用卡片自带的缩略图）。
        if not episodes:
            cur = thumb or direct
            if cur:
                label = name.replace('$', '＄').replace('#', '＃')
                episodes.append('%s$%s' % (label, cur))
        # 封面用缩略图（之前改成原图优先是错的：原图没登录打不开，封面直接没了）。
        show = thumb or direct
        proxy = _img_url(show)
        content = ('类型：PikPak 图片\n格式：%s\n大小：%s\n名称：%s\n'
                   % (ext.upper(), _human_size(size), name))
        if proxy:
            content += '\n图片地址（可直接复制到浏览器打开）：\n' + proxy
            if ext in ('heic', 'heif', 'tif', 'tiff'):
                content += ('\n\n提示：%s 格式浏览器通常不能直接显示，'
                            '可把上面地址复制到系统图片查看器/转换工具打开。' % ext.upper())
        else:
            content += '\n暂时取不到图片直链（可能已失效或缺提取码）。'
        return {'vod_id': 'i.' + _pack({'u': url, 'fid': fid, 'n': name, 'sz': size, 'pic': thumb}),
                'vod_name': name, 'vod_pic': proxy,
                'vod_content': content, 'vod_remarks': '图片·' + ext.upper(),
                'vod_play_from': '图片' if episodes else '',
                'vod_play_url': '#'.join(episodes) if episodes else ''}

    def _share_file_detail(self, data):
        url = str(data.get('u') or '')
        fid = str(data.get('fid') or '')
        name = str(data.get('n') or '') or 'PikPak 视频'
        size = int(data.get('sz') or 0)
        sid, pid, pct = self._open_share(url)
        flags = ['原画']
        try:
            medias = self._share_medias(sid, fid, pct)
            if medias:
                self._dc_set('media', sid + '|' + fid, medias)
            names = []
            for m in medias:
                n = m.get('name') or '原画'
                if n not in names:
                    names.append(n)
            if names:
                flags = names
        except PikPakError:
            pass
        payload = _pack({'t': 's', 'u': url, 'sid': sid, 'anc': [fid] if fid else [],
                         'fid': fid, 'sz': size, 'n': name})
        label = name.replace('$', '＄').replace('#', '＃')
        # 每个画质一条线路（$$$ 分隔），每条线路内只有 1 集；
        # 之前把同一 payload 在同一线路内重复 N 次，导致播放器把「原画/480P」当成了两个不同的集。
        return {'vod_id': 'v.' + _pack({'u': url, 'fid': fid, 'n': name, 'sz': size,
                                        'pic': data.get('pic') or '', 'anc': [fid]}),
                'vod_name': name, 'vod_pic': data.get('pic') or '',
                'vod_content': 'PikPak 分享文件\n大小：%s\n链接：%s' % (_human_size(size), url),
                'vod_remarks': _human_size(size),
                'vod_play_from': '$$$'.join(flags),
                'vod_play_url': '$$$'.join('%s$%s' % (label, payload) for _ in flags)}

    def _drive_folder_detail(self, folder):
        if not self.token:
            raise AuthRequired('未配置 PikPak Token')
        obj = self._api('/drive/v1/files/%s' % folder, {'usage': 'FETCH'},
                        action='GET:/drive/v1/files/%s' % folder, auth=True)
        name = str(obj.get('name') or 'PikPak 文件夹')
        files = self._drive_list(folder)
        videos = [f for f in files if _is_video(f) and f.get('kind') != 'drive#folder']
        episodes = []
        for video in videos[:self.max_files]:
            payload = _pack({'t': 'd', 'fid': str(video.get('id') or ''),
                             'sz': video.get('size'), 'n': video.get('name')})
            episodes.append('%s$%s' % (str(video.get('name') or '视频').replace('$', '＄').replace('#', '＃'),
                                       payload))
        return {'vod_id': 'd.' + folder, 'vod_name': name, 'vod_pic': '',
                'vod_content': 'PikPak 文件夹：%s\n视频：%d 个' % (name, len(videos)),
                'vod_remarks': '%d 个视频' % len(videos),
                'vod_play_from': 'PikPak' if episodes else '',
                'vod_play_url': '#'.join(episodes)}

    def _drive_file_detail(self, fid):
        if not self.token:
            raise AuthRequired('未配置 PikPak Token')
        obj = self._drive_file(fid)
        name = str(obj.get('name') or 'PikPak 文件')
        payload = _pack({'t': 'd', 'fid': fid, 'sz': obj.get('size'), 'n': name})
        return {'vod_id': 'f.' + fid, 'vod_name': name, 'vod_pic': obj.get('thumbnail_link') or '',
                'vod_content': 'PikPak 网盘文件\n大小：%s' % _human_size(obj.get('size')),
                'vod_remarks': _human_size(obj.get('size')),
                'vod_play_from': 'PikPak', 'vod_play_url': '%s$%s' % (name, payload)}

    # ------------------------------------------------------------------ 播放
    def _sheet_items(self):
        """读公开 Google Sheet（gviz CSV），每行取「描述 + PikPak 链接」生成条目；带磁盘缓存。"""
        if not self.sheet_url:
            return []
        sid_match = re.search(r'/spreadsheets/d/([A-Za-z0-9_-]+)', self.sheet_url)
        if not sid_match:
            return []
        sid = sid_match.group(1)
        cache = self._tg_cache_load()
        key = 'sheet|%s|%s' % (sid, self.sheet_gid)
        hit = cache.get(key)
        if hit and isinstance(hit, dict) and (time.time() - hit.get('t', 0) < self.sheet_cache_ttl):
            return [dict(x) for x in (hit.get('items') or [])]
        csv_url = 'https://docs.google.com/spreadsheets/d/%s/gviz/tq?tqx=out:csv&gid=%s' % (sid, self.sheet_gid)
        try:
            import csv as _csv
            import io
            status, hdrs, data, final = self._req(csv_url, headers={'Accept': 'text/csv'})
            if status != 200 or not data:
                return []
            text = data.decode('utf-8-sig', 'replace')
            rows = list(_csv.reader(io.StringIO(text)))
        except Exception as exc:
            print('[pikpak] 表格读取失败：%s' % str(exc)[:160])
            return []
        items = []
        for row in rows:
            link, desc = '', ''
            for cell in row:
                cell = str(cell or '').strip()
                if not cell:
                    continue
                found = re.search(r'https?://(?:mypikpak\.com|mypikpak\.net|pikpak\.me)/s/[A-Za-z0-9_-]+', cell)
                if found and not link:
                    link = found.group(0)
                elif not desc:
                    desc = cell
            if not link:
                continue
            sid2, _ = self._parse_share(link)
            if not sid2:
                continue
            items.append({'vod_id': 'n.' + _pack({'u': link, 'fid': ''}),
                          'vod_name': desc[:80] or ('PikPak ' + sid2[:8]),
                          'vod_pic': '', 'vod_tag': 'folder', 'vod_remarks': '表格资源',
                          'vod_content': '分享链接：%s' % link})
        cache[key] = {'t': time.time(), 'items': items}
        self._tg_cache_save(cache)
        return items

    def _winbox_proxy(self):
        base = os.path.dirname(os.path.abspath(__file__)) if '__file__' in globals() else os.getcwd()
        for _ in range(6):
            path = os.path.join(base, 'proxy.json')
            if os.path.isfile(path):
                try:
                    with open(path, 'r', encoding='utf-8-sig') as fh:
                        obj = json.load(fh)
                    settings = obj.get('settings')
                    if isinstance(settings, str):
                        settings = json.loads(settings)
                    if isinstance(settings, dict):
                        return bool(settings.get('enabled')), str(settings.get('url') or '')
                except Exception:
                    return False, ''
            parent = os.path.dirname(base)
            if parent == base:
                break
            base = parent
        return False, ''

    def _play_headers(self):
        return {'User-Agent': UA, 'Referer': 'https://mypikpak.com/'}

    def _media_proxy_ok(self):
        now = time.time()
        if self._mp_alive is not None and now - self._mp_check_at < 30:
            return self._mp_alive
        ok = False
        try:
            parsed = urllib.parse.urlparse(self.media_proxy_url)
            host = parsed.hostname or '127.0.0.1'
            port = parsed.port or 5575
            sock = socket.create_connection((host, port), timeout=0.6)
            sock.close()
            ok = True
        except Exception:
            ok = False
        self._mp_alive = ok
        self._mp_check_at = now
        return ok

    def _via_media_proxy(self, url):
        """把直链套一层本机媒体代理（多线程分段，拖动更快）；服务没起就原样返回。"""
        link = str(url or '')
        if not link or not self.media_proxy:
            return link
        if not self._media_proxy_ok():
            return link
        return '%s?url=%s&thread=%d' % (self.media_proxy_url,
                                        urllib.parse.quote(link, safe=''),
                                        self.media_proxy_thread)

    def _play_cache_key(self, share_id, file_id, flag):
        proxy_on, proxy_url = self._winbox_proxy()
        policy = '\0'.join((
            str(self.ext.get('prefer') or 'auto').lower(),
            '1' if self.auto_quality else '0',
            '1' if proxy_on else '0',
            self.media_proxy_url if self.media_proxy else '',
            str(self.media_proxy_thread) if self.media_proxy else '',
            # 线路选择现在取决于实测速度，而实测结果随代理节点变化：
            # 代理节点不同 = 实测结论不同 = 选出的线路可能不同，必须分开缓存。
            str(proxy_url or ''),
        ))
        policy_id = hashlib.sha256(policy.encode('utf-8', 'ignore')).hexdigest()[:12]
        return '%s|%s|%s|%s' % (share_id, file_id, str(flag or ''), policy_id)

    def _cache_play_result(self, cache_key, result):
        cached_result = dict(result)
        cached_result['_cache_signed_at'] = time.time()
        self._dc_set('play', cache_key, cached_result)

    def _play_share(self, data, flag):
        url = str(data.get('u') or '')
        if not url:
            raise PikPakError('播放参数缺失，请重新打开详情页')
        sid0 = self._parse_share(url)[0]
        fid = str(data.get('fid') or '')
        if not fid:
            raise PikPakError('播放参数缺少文件 ID')
        ck = self._play_cache_key(sid0, fid, flag)
        cached = self._dc_get('play', ck, 1800)
        if (isinstance(cached, dict) and cached.get('url')
                and not self._signed_url_stale(cached.get('url'), cached.get('_cache_signed_at'))):
            return {key: value for key, value in cached.items() if key != '_cache_signed_at'}
        _trace('before _open_share')
        sid, pid, pct = self._open_share(url)
        _trace('after _open_share')
        mkey = sid + '|' + fid
        # Fetch the share media metadata for each uncached play request.  The
        # returned URLs are signed and may expire independently of the list
        # cache, so reusing an older media list can yield a dead link even when
        # the play-result TTL has not elapsed.
        try:
            medias = self._share_medias(sid, fid, pct)
            if medias:
                self._dc_set('media', mkey, medias)
        except PikPakError:
            medias = []
        if not medias and self.token and self.use_token_restore:
            direct = self._restore_share(sid, fid, pct, str(data.get('n') or ''),
                                         data.get('anc') or [], data.get('size'))
            result = {'parse': 0, 'playUrl': '', 'url': self._via_media_proxy(direct),
                      'header': self._play_headers()}
            self._cache_play_result(ck, result)
            return result
        if not medias:
            if self.token:
                raise PikPakError('公共模式没有取到直链。可把 ext 里的 use_token_restore 设为 true，'
                                  '让源转存到你自己的网盘后再取流')
            raise PikPakError('公共模式没有取到直链。大文件通常需要配置 PikPak Token 并开启 use_token_restore')
        _trace('after medias (%d)' % len(medias))
        self._last_pick_probe = None
        picked = self._pick_media(medias, flag)
        result = {'parse': 0, 'playUrl': '', 'url': self._via_media_proxy(picked),
                  'header': self._play_headers()}
        if flag == '原画':
            original = next((m for m in medias if '原画' in str(m.get('name') or '')), None)
            if original and picked and picked != original.get('url'):
                probe = getattr(self, '_last_pick_probe', None)
                if probe:
                    # 只有真测过速才敢说「实测更慢」；否则只说明按默认策略选了转码。
                    result['msg'] = ('实测转码线路 %.0f KB/s 优于原画 %.0f KB/s，'
                                     '已自动切换（可在 ext 里设 prefer=quality 固定原画）'
                                     % (probe.get('alt_speed') or 0, probe.get('origin_speed') or 0))
                else:
                    result['msg'] = '已按默认策略选用转码线路（可在 ext 里设 prefer=quality 固定原画）'
        self._cache_play_result(ck, result)
        return result

    def _play_drive(self, data):
        if not self.token:
            raise AuthRequired('未配置 PikPak Token')
        fid = str(data.get('fid') or '')
        if not fid:
            raise PikPakError('播放参数缺少文件 ID')
        info = self._drive_file(fid)
        url = self._drive_link(info)
        if not url:
            raise PikPakError('PikPak 没有返回可播放直链（可能是受保护文件或会员限制）')
        return {'parse': 0, 'playUrl': '', 'url': self._via_media_proxy(url),
                'header': self._play_headers()}

    def _probe_proxy_tag(self):
        """测速缓存键里的代理节点标识：换节点结论就可能翻转，必须分开缓存。"""
        _proxy_on, proxy_url = self._winbox_proxy()
        return proxy_url or ''

    def _probe_lines_speed(self, urls, timeout=5.0):
        """并发实测多条线路的速度，返回 {url: KB/s}。测不出的线路不出现在结果里。

        为什么并发：串行测速会让每集首播多等数秒（实测两条线路约 5 秒），
        而线路之间互不依赖，并发后总耗时等于最慢的那条。
        """
        targets = [str(u or '').strip() for u in (urls or []) if str(u or '').strip()]
        if not targets:
            return {}
        results = {}
        threads = []

        def worker(link):
            try:
                speed = self._probe_line_speed(link, timeout=timeout)
            except Exception:
                speed = None
            if speed:
                results[link] = speed

        for link in targets:
            thread = threading.Thread(target=worker, args=(link,), daemon=True)
            thread.start()
            threads.append(thread)
        for thread in threads:
            thread.join(timeout + 1.0)
        return results

    def _probe_lines_speed_async(self, urls):
        """后台测速：立刻返回，让首播不被测速拖慢。

        实测测速要 5–6 秒，而取链本身已要 9 秒 —— 串在首播里等于起播多等
        6 秒。所以这里把测速丢到后台线程：本次播放按「已有缓存结论」或
        经验值决定，测速结果落盘后供下一集（及同一线路的后续集）使用。
        """
        targets = [str(u or '').strip() for u in (urls or []) if str(u or '').strip()]
        if not targets:
            return
        try:
            thread = threading.Thread(target=self._probe_lines_speed, args=(targets,),
                                      daemon=True)
            thread.start()
        except Exception:
            pass

    def _probe_line_speed(self, url, sample_bytes=131072, timeout=5.0, rounds=3):
        """实测一条线路的下载速度（KB/s）。测不出返回 None。

        为什么必须实测：`dl-z01a`（原画）与 `dl-a10b`（转码）谁更快取决于当前
        代理节点和当下的 CDN 状况，写死的经验值会长期失真（同一台机器换代理
        节点结论就可能反过来）。这里用 Range 只取固定字节数计时，失败或超时
        一律返回 None，由调用方回退到原有策略。

        为什么取多轮中位数：实测同一条线路单次读数抖动很大（实测 42–100 KB/s
        波动），单次测量会选错线路。多轮并发采样后取中位数更稳。

        结果按「完整直链 + 代理节点」缓存 30 分钟：速度是线路属性而非文件属性，
        但同一 CDN 主机上会挂不同档位（如 `dl-a10b-1531` 与 `dl-a10b-1533`），
        两者速度可能不同 —— 所以键必须含完整 URL，只用主机名会把档位速度串味。
        """
        link = str(url or '').strip()
        if not link:
            return None
        if not urllib.parse.urlsplit(link).hostname:
            return None
        # 测速是「CDN → 本机」这一段链路的速度，与账号无关（可跨账号共享），
        # 但与代理节点强相关：换节点结论就可能翻转，所以键里必须带上节点。
        probe_key = '%s|%s' % (link, self._probe_proxy_tag())
        cached = self._dc_get('probe', probe_key, 1800)
        if isinstance(cached, (int, float)) and cached > 0:
            return float(cached)
        if self.http is None:
            self._build_http()
        limit = max(int(sample_bytes), 1024)
        samples = []
        for _ in range(max(int(rounds), 1)):
            req = urllib.request.Request(link, method='GET')
            for key, value in self._play_headers().items():
                req.add_header(key, str(value))
            req.add_header('Range', 'bytes=0-%d' % (limit - 1))
            started = time.monotonic()
            total = 0
            try:
                with self.http.open(req, timeout=timeout) as resp:
                    if getattr(resp, 'status', 0) not in (200, 206):
                        continue
                    # 服务端可能忽略 Range 直接回全量：自己限量读，别把整片拉下来
                    while total < limit:
                        chunk = resp.read(min(65536, limit - total))
                        if not chunk:
                            break
                        total += len(chunk)
            except Exception:
                continue
            elapsed = time.monotonic() - started
            if total < 1024 or elapsed <= 0:
                continue
            speed = (total / 1024.0) / elapsed
            if speed > 0:
                samples.append(speed)
        if not samples:
            return None
        samples.sort()
        speed = samples[len(samples) // 2]
        self._dc_set('probe', probe_key, speed)
        return speed

    @staticmethod
    def _quality_rank(name):
        match = re.search(r'(\d{3,4})\s*[pP]', str(name or ''))
        if match:
            return int(match.group(1))
        if '原画' in str(name or ''):
            return 9999
        return 0

    def _pick_media(self, medias, flag):
        if not medias:
            return ''
        flag = str(flag or '')
        prefer = str(self.ext.get('prefer') or 'auto').lower()
        proxy_on, _ = self._winbox_proxy()

        exact = None
        for media in medias:
            if flag and flag == media.get('name'):
                exact = media
                break

        # 用户明确选了非原画，或 prefer=quality，或没开代理：尊重选择
        if exact and (prefer == 'quality' or flag != '原画' or not proxy_on or not self.auto_quality):
            return exact['url']

        if prefer == 'quality':
            for media in medias:
                if '原画' in str(media.get('name') or ''):
                    return media['url']
            return medias[0]['url']

        if proxy_on or prefer == 'speed':
            # 代理开着时，转码线路通常比原画快得多 —— 但「通常」不等于「此刻」：
            # 换代理节点、CDN 波动都会让结论翻转。实测一次原画与转码档的吞吐，
            # 只有转码**明显**更快（超过显著性阈值）才切，否则保留原画画质。
            original = next((m for m in medias if '原画' in str(m.get('name') or '')), None)
            candidates = [m for m in medias if '原画' not in str(m.get('name') or '')]
            if prefer == 'speed':
                # 用户明确要速度优先：不测速，直接取最高非原画档（起播最快的那档）
                if candidates:
                    return max(candidates, key=lambda m: self._quality_rank(m.get('name')))['url']
                return medias[0]['url']
            alt = (max(candidates, key=lambda m: self._quality_rank(m.get('name')))
                   if candidates else None)
            if not original or not alt:
                return medias[0]['url']
            if self.quality_probe_ratio <= 0:
                # 关闭实测：沿用固定策略（代理开启时用转码档）
                return alt.get('url')
            # 比较所有候选档位：只看最高档会漏掉明显更快的低档
            pool = [original] + candidates
            urls = [m.get('url') for m in pool]
            # 先看有没有现成的测速结论（上一集或 30 分钟缓存期内）。
            known = {}
            for media in pool:
                link = media.get('url')
                if not link:
                    continue
                cached = self._dc_get('probe', '%s|%s' % (link, self._probe_proxy_tag()),
                                       1800)
                if isinstance(cached, (int, float)) and cached > 0:
                    known[link] = float(cached)
            origin_speed = known.get(original.get('url'))
            if origin_speed:
                # 原画是基准：只有某条线路明显快于它才切，差距不显著就保留原画。
                # 实测抖动可达 2 倍（42–100 KB/s），无阈值会因噪声来回换线路。
                best_alt = None
                best_alt_speed = 0
                for media in candidates:
                    speed = known.get(media.get('url'))
                    if speed and speed > best_alt_speed:
                        best_alt, best_alt_speed = media, speed
                if best_alt and best_alt_speed >= origin_speed * self.quality_probe_ratio:
                    self._last_pick_probe = {'origin_speed': origin_speed,
                                             'alt_speed': best_alt_speed}
                    return best_alt.get('url')
                self._last_pick_probe = {'origin_speed': origin_speed,
                                         'alt_speed': best_alt_speed or None}
                return original.get('url')
            # 没有结论：不阻塞首播，按经验值选转码档，同时后台补测速，
            # 结果落盘后下一集（或同线路后续集）就能用上。
            self._probe_lines_speed_async(urls)
            return alt.get('url')

        # 没开代理：原画反而比 720P 直连快
        if exact:
            return exact['url']
        for media in medias:
            if '原画' in str(media.get('name') or ''):
                return media['url']
        return medias[0]['url']

    def _forget_csv(self, indexes=None):
        """删当前批次的记录：indexes=None 全删，否则按下标删。返回删掉的条数。"""
        rows = list(self._state.get('csv') or [])
        if indexes is None:
            count = len(rows)
            kept = []
        else:
            drop = set(int(i) for i in indexes)
            kept = [item for i, item in enumerate(rows) if i not in drop]
            count = len(rows) - len(kept)
        self._state['csv'] = kept
        # 同步回批次：只改「当前批次」，其它批次保持原样
        cur = str(self._state.get('csv_current') or '')
        batches = self._csv_batches()
        for b in batches:
            if str(b.get('id')) == cur:
                b['items'] = kept
                if not kept:
                    batches = [x for x in batches if str(x.get('id')) != cur]
                    nxt = batches[0] if batches else None
                    self._state['csv_current'] = str(nxt.get('id')) if nxt else ''
                    self._state['csv'] = (nxt.get('items') or []) if nxt else []
                break
        self._state['csv_batches'] = batches
        self._save_state()
        return count

    def _heal_stored_passwords(self):
        """就地修复旧版本导入时丢了提取码的已存链接：链接里没 pwd，但标题里
        写着「提取码：xxxx」时，把密码补到链接上并写回，不用重新导入。
        （密码只在 CSV 文件里、标题里也没有的，无法从已存数据里找回，
        那种仍需重新导入一次。）"""
        changed = False
        for key in ('csv', 'recent'):
            rows = self._state.get(key) or []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                url = str(row.get('u') or '')
                if not url or 'pwd=' in url or 'pass_code=' in url:
                    continue
                pwd = self._share_pwd(str(row.get('n') or ''))
                if not pwd:
                    continue
                row['u'] = url + ('&' if '?' in url else '?') + 'pwd=' + urllib.parse.quote(pwd)
                changed = True
        if changed:
            self._save_state()

    def _manage_csv_items(self):
        """「管理 CSV 导入」页：全选删除 + 每条单删。"""
        rows = self._state.get('csv') or []
        items = [{
            'vod_id': 'csv.del.all',
            'vod_name': '☑ 全选删除（全部 %d 条）' % len(rows),
            'vod_pic': '', 'vod_remarks': '点此确认全部删除',
            'vod_content': '确认后清空「表格导入」里的全部记录。',
        }]
        for i, row in enumerate(rows):
            if not isinstance(row, dict):
                continue
            url = str(row.get('u') or '')
            name = str(row.get('n') or '').strip() or ('PikPak 分享 ' + self._parse_share(url)[0][:8])
            items.append({
                'vod_id': 'csv.del.%d' % i,
                'vod_name': '🗑 删除：' + name,
                'vod_pic': '', 'vod_remarks': '单条删除',
                'vod_content': '分享链接：%s' % url,
            })
        return items

    def _manage_recent_items(self):
        """「管理解析记录」页：全选删除 + 每条单删。"""
        recent = self._state.get('recent') or []
        items = [{
            'vod_id': 'recent.del.all',
            'vod_name': '☑ 全选删除（全部 %d 条）' % len(recent),
            'vod_pic': '', 'vod_remarks': '点此确认全部删除',
            'vod_content': '确认后清空「外部解析」里的全部记录（不影响资源站/网盘）。',
        }]
        for i, entry in enumerate(recent):
            if not isinstance(entry, dict):
                continue
            name = str(entry.get('n') or '') or ('PikPak 分享 ' + str(entry.get('u') or '')[:8])
            items.append({
                'vod_id': 'recent.del.%d' % i,
                'vod_name': '🗑 删除：' + name,
                'vod_pic': '', 'vod_remarks': '单条删除',
                'vod_content': '分享链接：%s' % str(entry.get('u') or ''),
            })
        return items

    def _merge_phone_sync(self):
        """手机端自动合并电脑导出的 pikpak-sync.json（按链接去重，不覆盖本地记录）。"""
        bases = ['/storage/emulated/0/Download', '/sdcard/Download',
                 os.path.join(os.path.expanduser('~'), 'Download')]
        ext_storage = str(os.environ.get('EXTERNAL_STORAGE') or os.environ.get('ANDROID_STORAGE') or '').strip()
        if ext_storage:
            bases.insert(0, os.path.join(ext_storage, 'Download'))
        for base in bases:
            path = os.path.join(base, 'pikpak-sync.json')
            if not os.path.isfile(path):
                continue
            try:
                obj = json.load(open(path, encoding='utf-8-sig'))
                total = 0
                for key in ('recent', 'csv'):
                    incoming = obj.get(key) if isinstance(obj.get(key), list) else []
                    cur = self._state.setdefault(key, [])
                    seen = {str(x.get('u') or '') for x in cur if isinstance(x, dict)}
                    for item in incoming:
                        if not isinstance(item, dict):
                            continue
                        url = str(item.get('u') or '')
                        if not url or url in seen:
                            continue
                        cur.append(item)
                        seen.add(url)
                        total += 1
                if total:
                    self._save_state()
                print('[pikpak] 已从手机同步 %d 条记录' % total)
            except Exception as exc:
                print('[pikpak] 同步记录失败：%s' % str(exc)[:80])
            break


    def _scan_download_tables(self):
        """手机端导入：直接扫 Download 里的表格，绕开 APK 文件选择器（选 xls 会 native 闪退）。"""
        found = []
        csv_bases = ['/storage/emulated/0/Download', '/sdcard/Download',
                     '/storage/emulated/0', os.path.dirname(os.path.abspath(__file__))]
        ext_storage = str(os.environ.get('EXTERNAL_STORAGE') or os.environ.get('ANDROID_STORAGE') or '').strip()
        if ext_storage:
            csv_bases.insert(0, os.path.join(ext_storage, 'Download'))
        # Termux / 部分壳的 HOME 才是可写根，Download 挂在它下面
        home = str(os.environ.get('HOME') or '').strip()
        if home:
            csv_bases.insert(0, os.path.join(home, 'Download'))
            csv_bases.insert(1, home)
        for base in csv_bases:
            try:
                for fn in sorted(os.listdir(base)):
                    low = fn.lower()
                    if not low.endswith(('.csv', '.txt', '.xlsx', '.xls')):
                        continue
                    if low.endswith('.xls'):
                        # .xls 是 OLE2/BIFF 二进制，标准库读不了；
                        # 手机降级路径没有 SheetJS，只提示，交给中继（主进程）处理。
                        print('[pikpak] 降级扫描跳过 .xls（手机上 .xls 需要先用电脑转成 xlsx / CSV）: %s' % fn)
                        continue
                    full = os.path.join(base, fn)
                    if not os.path.isfile(full):
                        continue
                    if low.endswith('.xlsx'):
                        lines = self._read_xlsx_lines(full)
                    else:
                        raw2 = open(full, encoding='utf-8-sig', errors='ignore').read()
                        lines = raw2.splitlines()
                    for line in lines:
                        mm = re.search(_SHARE_LINK_RE, line, re.I)
                        if not mm:
                            continue
                        url3 = _normalize_share_link(mm.group(0))
                        # 提取码写在行里另一处（「提取码：xxxx」或单独一列）：补到链接上。
                        if 'pwd=' not in url3 and 'pass_code=' not in url3:
                            pwd = self._share_pwd(line)
                            if pwd:
                                url3 += ('&' if '?' in url3 else '?') + 'pwd=' + urllib.parse.quote(pwd)
                        parts = [x.strip().strip('"') for x in re.split(r'[,;\t]', line)]
                        nm = ''
                        for part in parts:
                            if not part or 'pikpak' in part.lower():
                                continue
                            if len(part) > len(nm):
                                nm = part
                        found.append({'u': url3, 'n': nm[:120]})
            except Exception:
                continue
            if found:
                break
        uniq = []
        seen = set()
        for it in found:
            if it['u'] in seen:
                continue
            seen.add(it['u'])
            uniq.append(it)
        self._add_csv_batch(uniq)
        self._save_state()
        return uniq




