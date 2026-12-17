// 本文件只提供通用技术实现：造铲子，不评判用它挖什么。
// 不因名称、标题、描述等文字信息判定内容或用途；用途与判断权归使用者。
// 猫源落档与运行时：导入期 prepare() 试启取站点清单并按内容哈希落盘；运行期 open() 同脚本共享一个进程。
import { createHash, randomUUID } from 'node:crypto';
import { mkdir, readFile, writeFile, rename } from 'node:fs/promises';
import { join } from 'node:path';
import { CatProcess, type CatLauncher } from './CatProcess';
import { CatStaleError, type CatSite } from '../../engine/spider/CatSpider';

const hash = (data: string | Buffer) => createHash('sha256').update(data).digest('hex');
const ROUTE = /^\/spider\/[\p{L}\p{N}_-]{1,96}\/(?:0|3|4)$/u;
const API = /^winbox-cat:([a-f\d]{32}):([a-f\d]{64}):(\/spider\/[\p{L}\p{N}_-]{1,96}\/(?:0|3|4))$/u;

function catalogue(raw: unknown, owner: string, sha: string) {
  if (!Array.isArray(raw) || raw.length > 500) throw new Error('猫源视频站点配置无效');
  const unique = new Set<string>();
  const sites: Record<string, unknown>[] = [];
  for (const s of raw) {
    const site = s as Record<string, unknown> | null;
    if (!site || site.enable === false || site.enable === 0) continue;
    if (typeof site.api !== 'string' || !ROUTE.test(site.api)) continue;
    if (typeof site.key !== 'string' || !site.key || site.key.length > 128) continue;
    const key = `cat_${owner.slice(0, 12)}_${hash(site.key).slice(0, 20)}`;
    if (unique.has(key)) throw new Error('猫源站点标识重复，未更新');
    unique.add(key);
    const name = (typeof site.name === 'string' ? site.name : site.key).replace(/[\x00-\x1f]/g, '').slice(0, 120);
    const searchable = site.searchable ?? site.supportSearch ?? true;
    sites.push({ key, name, type: 3, api: `winbox-cat:${owner}:${sha}:${site.api}`, searchable: Number(!!Number(searchable)), quickSearch: Number(!!Number(site.quickSearch ?? searchable)), filterable: Number(!!Number(site.filterable ?? 1)), ext: '', jar: '' });
  }
  if (!sites.length) throw new Error('猫源未返回可用视频站点，已保留原配置');
  return sites;
}

interface Session { id: string; process: CatProcess; sites: Map<string, CatSite>; users: number; closing: boolean; }

export class CatRegistry {
  private readonly sessions = new Map<string, Session>();
  private readonly preparing = new Set<CatProcess>();
  private closed = false;
  constructor(private readonly root: string, private readonly launcher: CatLauncher = 'node') {}

  async prepare(identity: string, code: Buffer, deadline: number) {
    const owner = hash(identity).slice(0, 32);
    const sha = hash(code);
    const directory = join(this.root, owner);
    await mkdir(directory, { recursive: true });
    if (this.closed || deadline <= Date.now()) throw new Error('猫源导入已取消或超时');
    if (this.preparing.size >= 2) throw new Error('正在加载其他猫源，请稍后再试');
    const child = new CatProcess(directory, this.launcher);
    this.preparing.add(child);
    try {
      const raw = await child.call('start', { code: code.toString('base64') }, deadline);
      const sites = catalogue(raw, owner, sha);
      const tmp = join(directory, randomUUID() + '.part');
      await writeFile(tmp, code, { flag: 'wx', mode: 0o600 });
      await rename(tmp, join(directory, sha + '.bin'));
      return JSON.stringify({ sites });
    } finally {
      await child.dispose();
      this.preparing.delete(child);
    }
  }

  static handles(api: string): boolean { return API.test(api); }

  async open(api: string, siteKey: string, extend: string): Promise<CatSite> {
    void siteKey;
    const parsed = API.exec(api);
    if (!parsed) throw new Error('猫源站点标识无效，请重新导入订阅');
    if (this.closed) throw new Error('猫源运行时已关闭');
    const [, owner, sha, route] = parsed;
    const id = `${owner}:${sha}`;
    let session = this.sessions.get(id);
    if (session?.process.stopped) { this.sessions.delete(id); session = undefined; }
    if (!session) {
      const code = await readFile(join(this.root, owner, sha + '.bin')).catch(() => null);
      if (!code) throw new Error('猫源脚本已不在本机，请重新导入订阅');
      if (this.sessions.size >= 4) throw new Error('同时可用的猫源已达上限，请关闭其他订阅后重试');
      const process = new CatProcess(join(this.root, owner), this.launcher);
      session = { id, process, sites: new Map(), users: 0, closing: false };
      this.sessions.set(id, session);
      try { await process.call('start', { code: code.toString('base64') }, Date.now() + 45_000); }
      catch (error) { this.sessions.delete(id); await process.dispose(); throw error; }
    }
    const live = session;
    let site = live.sites.get(route);
    if (!site) { site = this.binding(live, route, extend); live.sites.set(route, site); }
    live.users += 1;
    return site;
  }

  private binding(session: Session, route: string, extend: string): CatSite {
    let released = false;
    const call = async (op: string, data: Record<string, unknown>, timeoutMs = 25_000) => {
      if (this.sessions.get(session.id) !== session || session.closing) throw new CatStaleError();
      try { const value = await session.process.call(op, { route, data }, Date.now() + timeoutMs); return JSON.stringify(value ?? {}); }
      catch (error) { if (session.process.stopped) throw new CatStaleError(); throw error; }
    };
    const filtersOf = (value: Record<string, string> | undefined) => (value && typeof value === 'object' ? value : {});
    return {
      init: (value: string) => call('init', { extend: value || extend || '' }).then(() => undefined),
      homeContent: (filter: boolean) => call('home', { filter: !!filter }),
      homeVideoContent: () => call('home', {}),
      categoryContent: (tid, pg, filter, ext) => call('category', { id: tid, page: pg, filter: !!filter, filters: filtersOf(ext), extend: filtersOf(ext) }),
      detailContent: (ids: string[]) => call('detail', { id: ids.length > 1 ? ids : ids[0] ?? '' }),
      searchContent: (key, quick, pg) => call('search', { wd: key, page: pg, quick: !!quick }),
      playerContent: (flag, id, vipFlags) => call('play', { flag, id, vip: vipFlags || [] }),
      close: () => { if (released) return; released = true; session.users -= 1; if (session.users > 0 || session.closing) return; session.closing = true; if (this.sessions.get(session.id) === session) this.sessions.delete(session.id); void session.process.dispose(); },
      destroy: async () => undefined,
    };
  }

  async dispose() {
    this.closed = true;
    const long = [...this.sessions.values()].map((s) => s.process);
    this.sessions.clear();
    await Promise.all([...long, ...this.preparing].map((p) => p.dispose()));
  }
}
