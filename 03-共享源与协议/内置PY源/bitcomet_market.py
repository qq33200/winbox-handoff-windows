# 本文件只提供通用技术实现：造铲子，不评判用它挖什么。
# 不因名称、标题、描述等文字信息判定内容或用途；用途与判断权归使用者。
"""Read-only BitComet PeerShares -> independent transactional Win-Box index.

Market(source, index).sync/status/query are the public interface. No engine,
network, source updates, history import, or automatic metadata fetching.
"""
from contextlib import closing
import base64
import json
import os
from pathlib import Path
import re
import sqlite3
import time
import urllib.parse


class Market:
    MAX_ROWS = 250000
    MAX_BYTES = 512 * 1024 * 1024
    TIMEOUT_SECONDS = 15

    def __init__(self, source, index):
        self.source = Path(source).resolve()
        self.index = Path(index).resolve()
        if self.source == self.index:
            raise ValueError('市场索引不能与 BitComet 源同一文件')
        # Never write inside BitComet's own tree: it may be a read-only USB copy,
        # and writes there would break the "we only read" promise. Guard the
        # folder holding the market db, plus its parent only when that parent is
        # recognisably a BitComet install — never guess from depth alone.
        guarded = [self.source.parent]
        program = self.source.parent.parent
        if any((program / name).is_file() for name in ('BitComet.exe', 'BitComet_x64.exe')):
            guarded.append(program)
        for folder in guarded:
            if self.index == folder or folder in self.index.parents:
                raise ValueError('市场索引不能放在 BitComet 安装或数据目录内')
        self._error = ''

    def _open_index(self):
        self.index.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(str(self.index), timeout=2)
        db.execute('CREATE TABLE IF NOT EXISTS items ('
                   'hash TEXT PRIMARY KEY,title TEXT,size INTEGER,category TEXT,'
                   'created INTEGER,added INTEGER)')
        db.execute('CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY,value TEXT)')
        db.commit()
        return db

    @staticmethod
    def _index_sort_columns(db, table='items'):
        """Only the default sort gets an index.

        `added DESC` is what the market category always uses, so one index pays
        for itself. Indexing `size`/`title` as well trebled the file for sorts
        the UI rarely requests, so those stay full scans.
        """
        db.execute('CREATE INDEX IF NOT EXISTS %s_added ON %s(added DESC)' % (table, table))

    def _write_index(self, batch):
        """Fill a shadow table, then swap it in one transaction.

        A crash or budget overrun leaves the previous good index untouched; the
        swap is a rename inside SQLite, so readers never see a half-filled list.
        `batch` is a generator of already-normalized rows and may raise to abort.
        """
        with closing(self._open_index()) as dst, dst:
            dst.execute('DROP TABLE IF EXISTS items_next')
            dst.execute('CREATE TABLE items_next ('
                        'hash TEXT PRIMARY KEY,title TEXT,size INTEGER,category TEXT,'
                        'created INTEGER,added INTEGER)')
            skipped = 0
            seen = 0
            with closing(dst.cursor()) as cur:
                for ih, title, size, category, created, added, bad in batch():
                    seen += 1
                    if bad:
                        skipped += 1
                        continue
                    cur.execute('INSERT OR IGNORE INTO items_next VALUES (?,?,?,?,?,?)',
                                (ih, title[:4096], size, category[:128], created, added))
            kept = dst.execute('SELECT count(*) FROM items_next').fetchone()[0]
            # An empty source is legitimate: BitComet can be set to clear its
            # collection on exit. Only a source that *had* rows but yielded no
            # usable ones signals a format change, and must not erase old data.
            if seen and not kept:
                # Roll back the shadow table, then leave no debris behind.
                dst.rollback()
                try:
                    with closing(self._open_index()) as clean, clean:
                        clean.execute('DROP TABLE IF EXISTS items_next')
                except (OSError, sqlite3.Error):
                    pass
                raise ValueError('市场有记录但没有可用的 v1 哈希条目；未替换旧索引')
            dst.execute('DROP TABLE IF EXISTS items')
            dst.execute('ALTER TABLE items_next RENAME TO items')
            # Sort indexes must be recreated for the new table (the old ones died
            # with the dropped table); cheap at sync time, and they keep deep
            # paging / name sorting off a full scan.
            self._index_sort_columns(dst)
            meta = {'source': str(self.source), 'synced_at': time.time(),
                    'count': kept, 'skipped': skipped, 'error': ''}
            dst.execute('INSERT OR REPLACE INTO meta VALUES (?,?)', ('status', json.dumps(meta)))

    def sync(self):
        try:
            if self.source.name.lower() != 'peer_shares.db':
                raise ValueError('仅支持市场 peer_shares.db，不导入下载历史或本人共享')
            if self.source.stat().st_size > self.MAX_BYTES:
                raise ValueError('市场源超过大小上限')
            deadline = time.monotonic() + self.TIMEOUT_SECONDS
            with closing(sqlite3.connect(self.source.as_uri() + '?mode=ro', uri=True, timeout=1)) as src:
                src.execute('PRAGMA query_only=ON')
                src.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
                # One read transaction = one consistent SQLite snapshot (WAL included).
                src.execute('BEGIN')
                kind = src.execute('SELECT type FROM sqlite_master WHERE name=?', ('PeerShares',)).fetchone()
                columns = {row[1] for row in src.execute('PRAGMA table_info(PeerShares)')}
                required = {'hash', 'title', 'size', 'category', 'createtime', 'added_time'}
                if kind != ('table',) or not required.issubset(columns):
                    raise ValueError('市场表结构不支持')
                cursor = src.execute('SELECT hash,title,size,category,createtime,added_time FROM PeerShares')
                state = {'seen': 0}

                def batch():
                    for raw in cursor:
                        state['seen'] += 1
                        if state['seen'] > self.MAX_ROWS or time.monotonic() > deadline:
                            raise ValueError('市场同步超过处理预算')
                        yield self._row(raw)

                self._write_index(batch)
            self._error = ''
        except (OSError, sqlite3.Error, ValueError) as exc:
            # Never emit a private filename, database message or entry title in UI errors.
            if isinstance(exc, FileNotFoundError):
                self._error = '市场源不存在，保留上次成功索引'
            elif isinstance(exc, sqlite3.Error):
                self._error = '市场数据库忙碌、损坏或结构不支持，保留上次成功索引'
            else:
                self._error = '市场同步失败或超过预算，保留上次成功索引'
        if self._error:
            try:
                with closing(self._open_index()) as dst, dst:
                    dst.execute('INSERT OR REPLACE INTO meta VALUES (?,?)',
                                ('attempt', json.dumps({'source': str(self.source), 'error': self._error})))
            except (OSError, sqlite3.Error):
                pass
        else:
            with closing(self._open_index()) as dst, dst:
                dst.execute('DELETE FROM meta WHERE key=?', ('attempt',))
        return self.status()

    @staticmethod
    def _row(raw):
        """Normalize one PeerShares row to (hash,title,size,category,created,added,bad)."""
        ih, title, size, category, created, added = raw
        ih = str(ih or '').strip().lower()
        if len(ih) == 32:
            try:
                ih = base64.b32decode(ih.upper()).hex()
            except (ValueError, TypeError):
                ih = ''
        title = str(title or '').strip()
        bad = (not re.fullmatch(r'[0-9a-f]{40}', ih) or not title
               or not isinstance(size, int) or isinstance(size, bool) or size < 0)
        created = created if isinstance(created, int) and not isinstance(created, bool) and created >= 0 else 0
        added = added if isinstance(added, int) and not isinstance(added, bool) and added >= 0 else 0
        return ih, title, size, str(category or ''), created, added, bad

    def status(self):
        meta = {}
        error = self._error
        if self.index.is_file():
            try:
                with closing(sqlite3.connect(self.index.as_uri() + '?mode=ro', uri=True, timeout=1)) as db:
                    row = db.execute('SELECT value FROM meta WHERE key=?', ('status',)).fetchone()
                    meta = json.loads(row[0]) if row else {}
                    attempt = db.execute('SELECT value FROM meta WHERE key=?', ('attempt',)).fetchone()
                    attempt = json.loads(attempt[0]) if attempt else {}
                    if attempt.get('source') == str(self.source):
                        error = error or attempt.get('error', '')
            except (OSError, sqlite3.Error, ValueError, TypeError):
                meta = {}
        if meta.get('source') != str(self.source):
            meta = {}
        return dict(meta, source=str(self.source), count=meta.get('count', 0),
                    state='stale' if error and meta else ('error' if error else ('ready' if meta else 'uninitialized')),
                    error=error)

    def categories(self):
        """[(category, count)] newest-first, empty names dropped."""
        rows = []
        if not self.index.is_file():
            return rows
        try:
            with closing(sqlite3.connect(self.index.as_uri() + '?mode=ro', uri=True, timeout=1)) as db:
                meta = db.execute('SELECT value FROM meta WHERE key=?', ('status',)).fetchone()
                if not meta or json.loads(meta[0]).get('source') != str(self.source):
                    return rows
                for name, count in db.execute(
                        'SELECT category, count(*) FROM items WHERE category<>? '
                        'GROUP BY category ORDER BY count(*) DESC, category', ('',)):
                    rows.append((name, count))
        except (OSError, sqlite3.Error, ValueError, TypeError):
            return []
        return rows

    def query(self, keyword='', page=1, sort='added', category=''):
        result = {'page': max(1, int(page or 1)), 'pagecount': 1, 'limit': 40, 'total': 0,
                  'items': [], 'status': self.status()}
        if not result['status'].get('synced_at'):
            return result
        orders = {'added': 'added DESC,hash ASC', 'name': 'title COLLATE NOCASE,hash ASC',
                  'size': 'size DESC,hash ASC'}
        where, args = [], []
        for word in str(keyword or '').casefold().split()[:16]:
            where.append('instr(casefold(title),?) > 0')
            args.append(word)
        if category:
            where.append('category=?')
            args.append(str(category))
        clause = ' WHERE ' + ' AND '.join(where) if where else ''
        try:
            with closing(sqlite3.connect(self.index.as_uri() + '?mode=ro', uri=True, timeout=1)) as db:
                db.create_function('casefold', 1, lambda s: str(s).casefold())
                db.execute('BEGIN')
                # Recheck within the read snapshot, so a source change can't mix indexes.
                meta = db.execute('SELECT value FROM meta WHERE key=?', ('status',)).fetchone()
                if not meta or json.loads(meta[0]).get('source') != str(self.source):
                    return result
                result['total'] = db.execute('SELECT count(*) FROM items' + clause, args).fetchone()[0]
                result['pagecount'] = max(1, (result['total'] + 39) // 40)
                # Clamp to a real page: an arbitrary page must not trigger a huge OFFSET scan.
                result['page'] = min(result['page'], result['pagecount'])
                rows = db.execute('SELECT hash,title,size,category,created,added FROM items' + clause +
                                  ' ORDER BY ' + orders.get(sort, orders['added']) + ' LIMIT 40 OFFSET ?',
                                  args + [(result['page'] - 1) * 40])
                for ih, title, size, cat, created, added in rows:
                    result['items'].append({'hash': ih, 'title': title, 'size': size, 'category': cat,
                                            'created': created, 'added': added,
                                            'magnet': 'magnet:?xt=urn:btih:' + ih + '&dn=' + urllib.parse.quote(title)})
        except (OSError, sqlite3.Error, ValueError):
            result['status'] = dict(result['status'], state='error', error='市场索引读取失败')
            result.update(total=0, pagecount=1, page=1, items=[])
        return result
