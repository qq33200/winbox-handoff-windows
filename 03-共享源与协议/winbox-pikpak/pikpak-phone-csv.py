# @tvbox-source
# -*- coding: utf-8 -*-
"""
PikPak 网盘源（Win-Box / CatVod type=3 Python 源）

设计目标：对齐 uz影视 的 panTools-PikPak 能力，但不依赖 uz 运行时：
  * 粘贴 PikPak 分享链接（mypikpak.com/s/... 或 pikpak.me/s/...）直接解析播放
  * 支持 PikPak 账号 Token：浏览「我的网盘」、取原画直链、公共模式失败时转存兜底
  * 支持按 TG 公开频道扫描 PikPak 分享链接（可选，需能访问 t.me）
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
import http.cookiejar
import json
import os
import re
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
from concurrent.futures import ThreadPoolExecutor, as_completed
from html.parser import HTMLParser

_ANDROID = (sys.platform.startswith('linux') and
            (os.path.exists('/system/build.prop') or
             bool(os.environ.get('ANDROID_ROOT'))))
MOBILE = (os.name != 'nt') or _ANDROID or bool(os.environ.get('PIKPAK_MOBILE'))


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

_TG_URL_RE = re.compile(r'^(?:https?://)?(?:t\.me|telegram\.me)/(?:s/)?([A-Za-z0-9_]{4,32})/?$', re.I)
_TG_AT_RE = re.compile(r'^@([A-Za-z0-9_]{4,32})$')
_TG_PREFIX_RE = re.compile(r'^tg[:：]\s*([A-Za-z0-9_]{4,32})$', re.I)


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


def _tg_title(value, url=''):
    """清洗 TG 链接旁的按钮文案，保留真正的文件名。"""
    text = _TG_WEB_URL.sub(' ', str(value or '')).replace('\u200b', '').replace('\ufeff', '')
    text = ' '.join(text.split()).strip(' |')
    text = re.sub(r'\s+is shared on PikPak\s*$', '', text, flags=re.I)
    text = re.sub(r'^(?:资源名称|文件名|名称|片名|标题)\s*[:：]\s*', '', text).strip()
    if (not text or re.fullmatch(
            r'(?:pikpak\s+drive\s+ibb|pikpak(?:\s*(?:云盘|网盘|分享|链接|share))?|'
            r'(?:点击|点此|点我|立即|前往)?'
            r'(?:查看|打开|下载|获取|分享|保存|提取|链接|直达|网盘)(?:资源|文件|链接|分享|地址)?|'
            r'(?:提取码|密码|大小|文件大小|链接|下载地址|资源链接)(?:\s*[:：].*)?|'
            r'(?:download|click here|open|view)(?: on pikpak)?)\s*[:：]?',
            text, re.I)):
        return ''
    return text[:120]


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

四、大文件
公共模式拿不到原画时，可把 use_token_restore 设为 true：
  {"token":"Bearer ...","use_token_restore":true}
它会先把文件转存到你的网盘再取直链（会占用网盘空间）。

五、TG 频道扫描（可选）
  方式一：直接进首页「TG 频道」→「➕ 添加 TG 频道」，到搜索框粘贴 t.me/xxx 或 @xxx；
  方式二：在 ext 里写 {"channels":["频道username1","频道username2"]}
首页「TG 频道」里会列出这些频道；搜索关键词时也会在频道里找，也会同时检索已导入的 CSV 资源。
仅支持公开频道，且本机要能访问 t.me。
"""


class PikPakError(Exception):
    pass


class RegionBlocked(PikPakError):
    pass


class AuthRequired(PikPakError):
    pass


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
        self._state_path = ''
        self._state = {'recent': [], 'created': [], 'csv': [], 'csv_batches': [], 'csv_current': '', 'tg_channels': [], 'paste': []}
        self._state_lock = threading.RLock()
        self._disk_cache = {}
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
        print('[pikpak] 脚本版本 2026-12-01-xls max_csv=%d（0=不限制）' % self.max_csv)
        # 分页默认跟随 max_files：一个目录最多也就这么多条，没必要再单独截一刀
        # +20 是给顶部两个「播放整个文件夹」入口留的余量，避免刚好差一条又翻页
        self.page_size = self._int(self.ext.get('page_size'), self.max_files + 20, 20, 5000)
        self.max_depth = self._int(self.ext.get('max_depth'), 3, 1, 20)
        self.max_folders = self._int(self.ext.get('max_folders'), 40 if MOBILE else 120, 5, 1000)
        self.detail_budget = self._int(self.ext.get('detail_budget'), 15, 5, 120)
        self.tg_pages = self._int(self.ext.get('tg_pages'), 2, 1, 10)
        self.tg_cache_ttl = self._int(self.ext.get('tg_cache_ttl'), 300, 30, 3600)
        self.use_token_restore = bool(self.ext.get('use_token_restore'))
        self.auto_quality = self.ext.get('auto_quality', True) is not False
        self.sheet_url = str(self.ext.get('sheet_url') or '').strip()
        self.sheet_gid = str(self.ext.get('sheet_gid') or '0').strip()
        self.sheet_cache_ttl = self._int(self.ext.get('sheet_cache_ttl'), 600, 60, 86400)
        self.remember_recent = self.ext.get('remember_recent', True) is not False
        # Win-Box 自带的 drpyS 媒体代理（多线程 + Range），默认可用来加速 PikPak 直链
        # 实测代理速度不稳定（有时比直连慢一半），默认关闭；需要时在 ext 里开启
        self.media_proxy = self.ext.get('media_proxy', False) is True
        self.media_proxy_url = str(self.ext.get('media_proxy_url')
                                   or 'http://127.0.0.1:5575/proxy')
        self.media_proxy_thread = self._int(self.ext.get('media_proxy_thread', 4), 4, 1, 16)
        self._mp_alive = None
        self._mp_check_at = 0.0
        self._build_http()
        self._load_state()
        # 老记录的「单链下钻」结果后台补齐：算一次写回 state，之后点开直达最深层
        try:
            threading.Thread(target=self._prefill_later, daemon=True).start()
        except Exception:
            pass
        if self.token and self._jwt_expired(self.token):
            print('[pikpak] token 已过期，请重新获取')

    def destroy(self):
        self._save_state()

    # ------------------------------------------------------------------ 配置
    @staticmethod
    def _int(value, default, low, high):
        try:
            return max(low, min(high, int(value)))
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
        handlers = [urllib.request.HTTPCookieProcessor(self.jar)]
        if self.proxy:
            handlers.append(urllib.request.ProxyHandler({'http': self.proxy, 'https': self.proxy}))
        try:
            ctx = ssl._create_unverified_context()
            handlers.append(urllib.request.HTTPSHandler(context=ctx))
        except Exception:
            pass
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
        try:
            with self.http.open(req, timeout=timeout or self.timeout) as resp:
                return resp.status, dict(resp.headers), resp.read(), resp.geturl()
        except urllib.error.HTTPError as exc:
            try:
                data = exc.read()
            except Exception:
                data = b''
            return exc.code, dict(exc.headers or {}), data, url
        except Exception as exc:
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
        with self._cap_lock:
            return self._captcha_locked(action, deadline)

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
        except Exception:
            pass
        self._dc_load()
        self._upgrade_recent_play_ids()
        if MOBILE:
            # 手机上 App 可能另存了一份源数据（换包/升级时），合进来避免记录丢失
            self._merge_phone_sync()
        self._heal_stored_passwords()

    def _cache_file(self):
        base = os.path.dirname(self._state_path) if self._state_path else tempfile.gettempdir()
        return os.path.join(base, 'pikpak-cache.json')

    def _dc_load(self):
        try:
            path = self._cache_file()
            if os.path.isfile(path):
                with open(path, encoding='utf-8') as fh:
                    obj = json.load(fh)
                if isinstance(obj, dict):
                    self._disk_cache = obj
        except Exception:
            self._disk_cache = {}

    def _dc_get(self, kind, key, ttl):
        entry = (self._disk_cache.get(kind) or {}).get(str(key))
        if isinstance(entry, dict) and entry.get('t', 0) + ttl > time.time():
            return entry.get('v')
        return None

    def _dc_set(self, kind, key, value):
        try:
            bucket = self._disk_cache.setdefault(kind, {})
            bucket[str(key)] = {'v': value, 't': time.time()}
            if len(bucket) > 500:
                for k in list(bucket)[:200]:
                    bucket.pop(k, None)
            tmp = self._cache_file() + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as fh:
                json.dump(self._disk_cache, fh, ensure_ascii=False)
            os.replace(tmp, self._cache_file())
        except Exception:
            pass

    def _save_state(self):
        if not self._state_path:
            return False
        try:
            with self._state_lock:
                tmp = self._state_path + '.tmp'
                with open(tmp, 'w', encoding='utf-8') as fh:
                    json.dump(self._state, fh, ensure_ascii=False)
                os.replace(tmp, self._state_path)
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
            if not obj.get('next_page_token'):
                self._files_cache[(sid, pid or '', pct)] = (time.time(), files[:self.max_files])
            self._share_cache[url] = (sid, pid, pct, time.time())
            self._dc_set('session', url, [sid, pid, pct])
            return sid, pid, pct
        # 大多数公开分享不需要先访问分享页；直接调 detail 能省 1.5~2s。
        # 需要提取码/风控的分享再回退去拿 passcode cookie。
        try:
            obj = self._share_page(sid, pid, '')
            files = [f for f in (obj.get('files') or []) if isinstance(f, dict)]
            if not obj.get('next_page_token'):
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

    def _share_page(self, sid, pid, pct, page_token=''):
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
                        action='GET:/drive/v1/share/detail')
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
        return obj

    def _share_files(self, sid, pid, pct, deadline=None):
        key = (sid, pid or '', pct or '')
        hit = self._files_cache.get(key)
        if hit and time.time() - hit[0] < 60:
            return hit[1]
        out = []
        token = ''
        for _ in range(10):
            if deadline and time.time() > deadline:
                break
            obj = self._share_page(sid, pid, pct, token)
            files = obj.get('files') or []
            out.extend([f for f in files if isinstance(f, dict)])
            token = str(obj.get('next_page_token') or '')
            if not token or len(out) >= self.max_files:
                break
        out = out[:self.max_files]
        self._files_cache[key] = (time.time(), out)
        return out

    def _walk_share(self, sid, pid, pct, prefix='', depth=0, out=None, seen=None,
                    base_pid='', anc=None, deadline=None, state=None):
        out = [] if out is None else out
        seen = set() if seen is None else seen
        seen_videos = set()
        anc = list(anc or [])
        if state is None:
            state = {'folders': 0, 'truncated': False}
        if deadline is None:
            deadline = time.time() + self.detail_budget
        queue = [(pid, prefix, anc, depth)]
        workers = 6
        while queue:
            if time.time() > deadline or state['folders'] >= self.max_folders or len(out) >= self.max_files:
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
                with ThreadPoolExecutor(max_workers=len(batch)) as pool:
                    futures = {pool.submit(self._share_files, sid, b[0], pct, deadline): b for b in batch}
                    for fut in as_completed(futures):
                        try:
                            results.append((futures[fut], fut.result()))
                        except Exception as exc:
                            print('[pikpak] 子目录读取失败：%s' % str(exc)[:100])
            # 按队列顺序处理结果，保证同一次展开的集顺序稳定（并发返回顺序不稳定）
            results.sort(key=lambda pair: batch.index(pair[0]))
            for (fid, pref, ancs, dep), files in results:
                for item in files:
                    if len(out) >= self.max_files or time.time() > deadline:
                        state['truncated'] = True
                        break
                    name = str(item.get('name') or '').strip() or '未命名'
                    if item.get('kind') == 'drive#folder':
                        state['folders'] += 1
                        folder_id = str(item.get('id') or '')
                        if dep < self.max_depth and state['folders'] < self.max_folders:
                            queue.append((folder_id, pref + name + '/', ancs + ([folder_id] if folder_id else []), dep + 1))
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
                if state['truncated']:
                    break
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

    def _share_dive(self, sid, target, pct):
        """单链自动下钻：当前目录只有一个文件夹、且没有其它文件，就直接进去，最多 5 层。

        不判断文件夹名（实测很多分享是「根 → 剧名 → 季 → 视频」的套娃）。
        出现多个文件夹、或目录里已经有视频/图片，就停下——免得跳过用户想选的那一层。
        返回 (最深可用目录 id, 该目录的文件列表, 下钻层数, 最深目录名)。
        """
        try:
            files = self._share_files(sid, target, pct)
        except PikPakError as exc:
            if target and '不存在' in str(exc):
                print('[pikpak] 目录 id 不可用，回退到分享根目录')
                _BAD_FOLDER_IDS[target] = time.time() + 3600
                target = ''
                files = self._share_files(sid, '', pct)
            else:
                raise
        hops = 0
        deep_name = ''
        while hops < self.MAX_DIVE:
            folders = [x for x in files if x.get('kind') == 'drive#folder']
            others = [x for x in files if x.get('kind') != 'drive#folder']
            if len(folders) != 1 or others:
                break
            inner = str(folders[0].get('id') or '')
            if not inner or inner == target:
                break
            try:
                inner_files = self._share_files(sid, inner, pct)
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
            files = self._share_files_safe(sid, pid, pct, time.time() + budget)
            # 有些分享根目录只有一个叫 "PikPak" 的壳文件夹，往里再走一层
            if len(files) == 1 and files[0].get('kind') == 'drive#folder' and str(files[0].get('name') or '').strip().lower() == 'pikpak':
                inner_fid = str(files[0].get('id') or '')
                if inner_fid:
                    files = self._share_files(sid, inner_fid, pct, time.time() + budget)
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

    # ------------------------------------------------------------------ 账号 Token 兜底
    def _restore_share(self, sid, fid, pct, name='', anc=None):
        if not self.token:
            raise AuthRequired('未配置 PikPak Token')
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
        # 通过最近事件找到刚转存的文件
        for _ in range(4):
            events = self._api('/drive/v1/events',
                               {'thumbnail_size': 'SIZE_MEDIUM', 'limit': 100},
                               action='GET:/drive/v1/events', auth=True)
            for event in events.get('events') or []:
                file_id = str(event.get('file_id') or '')
                if not file_id:
                    continue
                if name and str(event.get('file_name') or '') not in ('', name):
                    continue
                try:
                    info = self._drive_file(file_id)
                except PikPakError:
                    continue
                url = self._drive_link(info)
                if url:
                    self._state.setdefault('created', [])
                    if file_id not in self._state['created']:
                        self._state['created'] = (self._state['created'] + [file_id])[-200:]
                        self._save_state()
                    return url
            time.sleep(1.2)
        raise PikPakError('已转存但未取到直链，请稍后重试')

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
    def _drive_files(self, parent_id='', page_token=''):
        params = {'limit': 100, 'parent_id': parent_id, 'thumbnail_size': 'SIZE_LARGE',
                  'order': '3', 'folders_first': 'true'}
        if page_token:
            params['page_token'] = page_token
        return self._api('/drive/v1/files', params, action='GET:/drive/v1/files', auth=True)

    def _drive_list(self, parent_id=''):
        out = []
        token = ''
        for _ in range(6):
            obj = self._drive_files(parent_id, token)
            out.extend([f for f in (obj.get('files') or []) if isinstance(f, dict)])
            token = str(obj.get('next_page_token') or '')
            if not token or len(out) >= self.max_files:
                break
        return out[:self.max_files]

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

    def _tg_scan(self, channel, keyword='', pages=None, before=''):
        pages = 1 if before else (pages or self.tg_pages)
        cache = self._tg_cache_load()
        key = 'search2|' + json.dumps([channel.lower(), keyword, pages, before], ensure_ascii=False)
        hit = cache.get(key)
        if isinstance(hit, dict) and (time.time() - hit.get('t', 0) < self.tg_cache_ttl):
            return list(hit['items'])
        out = {}
        for _ in range(pages):
            text, error = self._tg_fetch_page(channel, keyword, before)
            if error:
                # 部分页失败时仍返回已抓到的链接，但别缓存不完整的搜索结果。
                return list(out.values())
            for item in self._tg_parse(text, channel):
                out.setdefault(item['u'], item)
            before = _tg_older_cursor(text, channel, before)
            if not before:
                break
        items = list(out.values())
        cache[key] = {'t': time.time(), 'items': items}
        self._tg_cache_save(cache)
        return items

    def _tg_parse(self, text, channel):
        parser = _TgPosts()
        parser.feed(text)
        out = {}
        for post in parser.posts:
            links = {}
            for url, label_parts in post['links']:
                label = _tg_title(''.join(label_parts), url)
                if url not in links or not links[url]:
                    links[url] = label
            missing = [url for url, label in links.items() if not label]
            local = _tg_local_titles(post['text'], len(missing), _tg_title, links.values())
            local_by_url = dict(zip(missing, local))
            caption = _TG_WEB_URL.sub(' ', ''.join(post['text']))
            caption = _tg_title(caption) if len(links) == 1 else ''
            for url, label in links.items():
                name = label or caption or local_by_url.get(url, '') or _tg_fallback_title(url)
                out.setdefault(url, {'u': url, 'n': name, 'p': post['pic'], 't': post['time'], 'ch': channel})
        return list(out.values())

    # ------------------------------------------------------------------ CatVod 接口
    def homeContent(self, filter):
        classes = []
        classes.append({'type_id': 'recent', 'type_name': '外部解析'})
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

    def categoryContent(self, tid, pg, filter, extend):
        tid = str(tid or '')
        page = self._int(pg, 1, 1, 9999)
        try:
            if tid.startswith('n.'):
                return self._share_browse(_unpack(tid[2:]), page)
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
                return self._page(items, page)
            if tid.startswith('csvb.'):
                batch = self._csv_batch_by_id(tid[5:])
                if batch is None:
                    return self._page([self._info_item('这个分类已经不在了',
                                                       '可能已被清空，返回「CSV 导入」重新选择。')], page)
                return self._page(self._csv_batch_items(batch), page)
            if tid == 'tg':
                return self._page(self._tg_home_items(), page)
            if tid == 'csv':
                items = self._csv_items(force_import=True)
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
                items, next_page = self._tg_items_paged(tid[3:], page)
                # Telegram 只给下一页的游标，不给总页数；仅在确实还有下一页时多报一页。
                return {'page': page, 'pagecount': page + int(next_page), 'limit': len(items),
                        'total': len(items), 'list': items}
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
            if vid == 'help':
                return {'list': [self._help_detail()]}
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

    def _search_result_key(self, item):
        """按分享链接的身份去重，避免 CSV、TG 与其它来源重复展示。"""
        content = str((item or {}).get('vod_content') or '')
        link = ''
        for match in re.finditer(_SHARE_LINK_RE, content, re.I):
            candidate = _normalize_share_link(match.group(0))
            if self._parse_share(candidate)[0]:
                link = candidate
                break
        if link:
            sid, fid = self._parse_share(link)
            if sid:
                return sid, fid, self._share_pwd(content)
        return str((item or {}).get('vod_id') or '')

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
        for channel in self._all_channels():
            try:
                for it in self._tg_scan(channel, text):
                    items.append(self._tg_item(it))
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
                key = self._search_result_key(item)
                if key in seen:
                    continue
                seen.add(key)
                dedup.append(item)
            return self._page(dedup, page)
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
    def _page(self, items, page):
        # 单文件兼容两端：
        #   桌面 — 数据在 _walk_share/_share_files 阶段已全量取回，再切 40 只是把已有数据
        #          藏起来（用户看到「共 40 条」但点进去 118 集就是这个误会），所以用动态 page_size；
        #   手机 — 影视壳列表渲染大块数据会卡，固定 40 更稳。
        size = 40 if MOBILE else max(20, min(int(getattr(self, 'page_size', 800) or 800), 5000))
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
        deadline = time.time() + budget
        changed = False
        try:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = {pool.submit(self._share_root_name, str(e.get('u') or ''), 5): e for e in todo}
                for fut in as_completed(futures, timeout=budget + 1):
                    if time.time() > deadline:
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

    def _csv_batch_items(self, batch):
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
            nm = str(row.get('n') or '').strip() or ('PikPak 分享 ' + self._parse_share(url)[0][:8])
            items.append({'vod_id': 'n.' + _pack({'u': url, 'fid': str(row.get('dir') or '')}),
                          'vod_name': nm, 'vod_pic': '', 'vod_tag': 'folder',
                          'vod_remarks': '表格', 'vod_content': '分享链接：%s' % url})
        return items

    def _csv_search_items(self, keyword):
        """在所有 CSV 批次（含旧版 csv 状态）中按标题、链接和批次名检索。"""
        needle = str(keyword or '').strip().casefold()
        if not needle:
            return []
        items = []
        for batch in self._csv_batches():
            batch_name = str(batch.get('name') or 'CSV')
            for row in batch.get('items') or []:
                if not isinstance(row, dict):
                    continue
                title = str(row.get('n') or '')
                url = str(row.get('u') or '').strip()
                if not url:
                    continue
                haystack = '\n'.join((title, url, batch_name)).casefold()
                if needle not in haystack:
                    continue
                name = title.strip() or ('PikPak 分享 ' + self._parse_share(url)[0][:8])
                items.append({
                    'vod_id': 'n.' + _pack({'u': url, 'fid': row.get('dir', '')}),
                    'vod_name': name,
                    'vod_pic': '', 'vod_tag': 'folder',
                    'vod_remarks': '表格·' + batch_name,
                    'vod_content': '分享链接：%s' % url,
                })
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
                rows.append({'u': u, 'n': str(it.get('n') or '')[:120]})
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

    def _fill_csv_names(self, budget=8.0, workers=6, limit=24):
        """CSV 里只有链接时，按 PikPak 真实名称补齐（并发 + 总超时），补到就写回。"""
        rows = self._all_csv_rows()
        todo = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            url = str(row.get('u') or '')
            name = str(row.get('n') or '').strip()
            if not url:
                continue
            if name and not name.startswith('PikPak 分享') and name.lower() != 'pikpak':
                continue
            todo.append(row)
            if len(todo) >= limit:
                break
        if not todo:
            return
        deadline = time.time() + budget
        changed = False
        try:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = {pool.submit(self._share_root_name, str(r.get('u') or ''), 6): r for r in todo}
                for fut in as_completed(futures, timeout=budget + 1):
                    if time.time() > deadline:
                        break
                    row = futures[fut]
                    try:
                        resolved = fut.result()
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
                name = 'PikPak 分享 ' + self._parse_share(url)[0][:8]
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
            return {'list': self._recent_items(quick=True)[:40]}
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
        saved = self._dc_get('tg_title', url, self.tg_cache_ttl)
        if isinstance(saved, str) and saved:
            return saved
        if time.monotonic() >= deadline:
            return ''
        sid, folder = self._parse_share(url)
        try:
            pwd = self._share_pwd(url)
            params = {'share_id': sid, 'limit': 20, 'thumbnail_size': 'SIZE_LARGE'}
            token = ''
            if pwd:
                obj = self._api('/drive/v1/share', {**params, 'pass_code': pwd}, deadline=deadline)
                if str(obj.get('share_status') or 'OK').upper() != 'OK':
                    return ''
                token = str(obj.get('pass_code_token') or '')
            elif not folder:
                obj = self._api('/drive/v1/share/detail', params, deadline=deadline)
                if str(obj.get('share_status') or 'OK').upper() != 'OK':
                    return ''
            if folder:
                if pwd and not token:
                    return ''
                info = self._api('/drive/v1/share/file_info',
                                 {'share_id': sid, 'file_id': folder, 'pass_code_token': token},
                                 deadline=deadline)
                name = str((info.get('file_info') or {}).get('name') or '').strip()
            else:
                files = [f for f in (obj.get('files') or []) if isinstance(f, dict) and str(f.get('name') or '').strip()]
                chosen = next((f for f in files if f.get('kind') == 'drive#folder' or _is_video(f)),
                              files[0] if files else {})
                name = str(chosen.get('name') or '').strip()
                if name and (len(files) > 1 or obj.get('next_page_token')):
                    name += ' 等'
            if name:
                self._dc_set('tg_title', url, name)
            return name
        except (PikPakError, AttributeError, TypeError, ValueError):
            # 名称只是补充信息，不能因为接口报错或超时丢掉分享。
            return ''

    def _tg_item(self, it, deadline=None):
        url = str(it.get('u') or '')
        real_name = self._tg_share_name(url, deadline) if deadline is not None else ''
        name = (_tg_title(real_name, url) or _tg_title(it.get('n'), url)
                or _tg_fallback_title(url))
        return {'vod_id': 'n.' + _pack({'u': url, 'fid': ''}), 'vod_name': name,
                'vod_pic': it.get('p') or '', 'vod_tag': 'folder',
                'vod_remarks': 'TG·' + str(it.get('ch') or ''),
                'vod_content': '分享链接：%s' % it['u']}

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
        return [self._tg_item(it) for it in self._tg_scan(channel)]

    def _tg_items_paged(self, channel, page):
        """客户端页只交付新分享；跳过无新链接的预览页，保存下一次要读的游标。"""
        page = max(1, int(page or 1))
        cache = self._tg_cache_load()
        prefix = 'page3|%s|' % channel.lower()
        ckey = prefix + str(page)
        hit = cache.get(ckey)
        if isinstance(hit, dict) and (time.time() - hit.get('t', 0) < self.tg_cache_ttl):
            return self._tg_page_items(hit)
        prev = cache.get(prefix + str(page - 1), {}) if page > 1 else {}
        nxt = prev.get('next', '')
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
        # 重建本页后，后续旧结果及去重口径可能已变化。
        for key in list(cache):
            if key.startswith(prefix) and int(key[len(prefix):]) > page:
                del cache[key]
        entry = {'t': time.time(), 'items': items, 'next': nxt}
        cache[ckey] = entry
        self._tg_cache_save(cache)
        return self._tg_page_items(entry)

    def _tg_page_items(self, entry):
        items, next_cursor = entry['items'], entry['next']
        if items:
            # 一整页共用名称查询预算，先保住所有链接，再尽力补真实名称。
            deadline = time.monotonic() + 4
            return [self._tg_item(it, deadline) for it in items], bool(next_cursor)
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
        return out

    # ------------------------------------------------------------------ 详情构造
    def _share_detail(self, url):
        sid, pid, pct = self._open_share(url)
        deadline = time.time() + self.detail_budget
        root = self._share_files(sid, pid, pct, deadline)
        state = {'folders': 0, 'truncated': False}
        videos = self._walk_share(sid, pid, pct, base_pid=pid, deadline=deadline, state=state)
        if not videos:
            if state.get('truncated'):
                raise PikPakError('这个分享的目录层级较深，自动展开在 %d 秒内没找到视频。'
                                  '请在网页里进入具体的分类/剧集文件夹，复制地址栏的完整链接'
                                  '（带 /<folderid> 和 ?pwd=）再搜；或在 ext 里调大 '
                                  'detail_budget / max_depth / max_folders。' % self.detail_budget)
            raise PikPakError('这个分享里没有视频文件（可能是空分享/需要提取码/已被取消）')
        videos.sort(key=lambda x: _natural_key(x['name']))
        title = ''
        if len(root) == 1 and root[0].get('kind') == 'drive#folder':
            title = str(root[0].get('name') or '')
        if not title or title.lower() == 'pikpak':
            title = 'PikPak 分享 ' + sid[:8]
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
        if state.get('truncated') or len(videos) >= self.max_files:
            content += ('\n注意：分享目录较大，本次只列出前 %d 个视频（上限 %d，'
                        '可在 ext 里调大 max_files / max_depth / detail_budget）。'
                        % (len(videos), self.max_files))
        self._remember(url, title)
        return {'vod_id': 's.' + _b64e(url), 'vod_name': title, 'vod_pic': pic,
                'vod_content': content, 'vod_remarks': '%d 个视频' % len(videos),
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
        deadline = time.time() + self.detail_budget
        state = {'folders': 0, 'truncated': False}
        deep = bool(data.get('deep'))
        if deep:
            videos = self._walk_share(sid, fid, pct, base_pid=fid, deadline=deadline, state=state)
        else:
            # 只取本目录的直接视频：与列表里「共 N 条」的计数保持一致，
            # 子目录各自还有入口，摊平会把别的文件夹的视频全并进来
            videos = []
            for item in self._share_files(sid, fid, pct, deadline):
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
            imgs = []
            try:
                imgs = [f for f in self._share_files(sid, fid, pct) if _is_image(f)]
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
        target, files, hops, deep_name = self._share_dive(sid, fid or pid, pct)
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
                files = self._share_files(sid, pdir or pid, pct, time.time() + 15)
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

    def _play_share(self, data, flag):
        url = str(data.get('u') or '')
        if not url:
            raise PikPakError('播放参数缺失，请重新打开详情页')
        sid0 = self._parse_share(url)[0]
        fid = str(data.get('fid') or '')
        if not fid:
            raise PikPakError('播放参数缺少文件 ID')
        ck = sid0 + '|' + fid + '|' + str(flag or '')
        cached = self._dc_get('play', ck, 1800)
        if isinstance(cached, dict) and cached.get('url'):
            return cached
        _trace('before _open_share')
        sid, pid, pct = self._open_share(url)
        _trace('after _open_share')
        mkey = sid + '|' + fid
        medias = self._dc_get('media', mkey, 600)
        if not isinstance(medias, list) or not medias:
            try:
                medias = self._share_medias(sid, fid, pct)
                if medias:
                    self._dc_set('media', mkey, medias)
            except PikPakError:
                medias = []
        if not medias and self.token and self.use_token_restore:
            direct = self._restore_share(sid, fid, pct, str(data.get('n') or ''),
                                         data.get('anc') or [])
            result = {'parse': 0, 'playUrl': '', 'url': self._via_media_proxy(direct),
                      'header': self._play_headers()}
            self._dc_set('play', ck, result)
            return result
        if not medias:
            if self.token:
                raise PikPakError('公共模式没有取到直链。可把 ext 里的 use_token_restore 设为 true，'
                                  '让源转存到你自己的网盘后再取流')
            raise PikPakError('公共模式没有取到直链。大文件通常需要配置 PikPak Token 并开启 use_token_restore')
        _trace('after medias (%d)' % len(medias))
        picked = self._pick_media(medias, flag)
        result = {'parse': 0, 'playUrl': '', 'url': self._via_media_proxy(picked),
                  'header': self._play_headers()}
        if flag == '原画':
            original = next((m for m in medias if '原画' in str(m.get('name') or '')), None)
            if original and picked and picked != original.get('url'):
                result['msg'] = '原画线路较慢，已自动切到更快的转码线路（可在 ext 里设 prefer=quality 固定原画）'
        self._dc_set('play', ck, result)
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
            # 代理开着时，a10b/转码线路通常比 z01a 原画快得多，选最高非原画档
            candidates = [m for m in medias if '原画' not in str(m.get('name') or '')]
            if candidates:
                best = max(candidates, key=lambda m: self._quality_rank(m.get('name')))
                return best['url']
            return medias[0]['url']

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