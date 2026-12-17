// 本文件只提供通用技术实现：造铲子，不评判用它挖什么。
// 不因名称、标题、描述等文字信息判定内容或用途；用途与判断权归使用者。
// 猫源 type3 蜘蛛适配器：只持有「脚本进程里某站点路由」的句柄，把 Spider 方法名映射成容器内 HTTP 路由。
import { Spider, type SpiderInit } from './Spider';

export interface CatSite {
  init(extend: string): Promise<void>;
  homeContent(filter: boolean): Promise<string>;
  homeVideoContent(): Promise<string>;
  categoryContent(tid: string, pg: string, filter: boolean, extend: Record<string, string>): Promise<string>;
  detailContent(ids: string[]): Promise<string>;
  searchContent(key: string, quick: boolean, pg: string): Promise<string>;
  playerContent(flag: string, id: string, vipFlags: string[]): Promise<string>;
  close(): void;
  destroy(): Promise<void>;
}

export class CatStaleError extends Error {
  constructor() { super('猫源会话已过期'); this.name = 'CatStaleError'; }
}

export type CatSiteOpener = (api: string, siteKey: string) => (() => Promise<CatSite>) | undefined;

export class CatSpider extends Spider {
  private stopped = false;
  private opening?: Promise<CatSite>;
  private current?: CatSite;
  private readonly pendings = new Set<Promise<void>>();

  constructor(init: SpiderInit, private readonly openSite: () => Promise<CatSite>) { super(init); }

  private release(site: CatSite): Promise<void> {
    try { site.close(); } catch { /* 句柄关闭失败不影响进程回收 */ }
    const done = Promise.resolve().then(() => site.destroy()).catch(() => undefined);
    this.pendings.add(done);
    void done.finally(() => this.pendings.delete(done)).catch(() => undefined);
    return done;
  }

  private async ready(): Promise<CatSite> {
    if (this.stopped) throw new Error('猫源会话已关闭');
    if (this.current) return this.current;
    if (!this.opening) {
      const opening = Promise.resolve().then(() => this.openSite()).then(async (site) => {
        if (this.stopped) { await this.release(site); throw new Error('猫源会话已关闭'); }
        try { await site.init(this.ext); } catch (error) { await this.release(site); throw error; }
        this.current = site;
        return site;
      });
      this.opening = opening;
      void opening.catch(() => { if (this.opening === opening) this.opening = undefined; });
    }
    return this.opening;
  }

  private reset(): void {
    const site = this.current;
    this.current = undefined;
    this.opening = undefined;
    if (site) void this.release(site);
  }

  private async run(call: (site: CatSite) => Promise<string>): Promise<string> {
    for (let attempt = 0; attempt < 2; attempt += 1) {
      const site = await this.ready();
      try {
        const value = await call(site);
        if (this.stopped) throw new Error('猫源会话已关闭');
        return value;
      } catch (error) {
        if (!(error instanceof CatStaleError) || attempt > 0) throw error;
        this.reset();
      }
    }
    throw new Error('猫源会话不可用，请重试');
  }

  override homeContent(filter: boolean): Promise<string> { return this.run((s) => s.homeContent(filter)); }
  override homeVideoContent(): Promise<string> { return this.run((s) => s.homeVideoContent()); }
  override categoryContent(tid: string, pg: string, filter: boolean, extend: Record<string, string>): Promise<string> { return this.run((s) => s.categoryContent(tid, pg, filter, extend || {})); }
  override detailContent(ids: string[]): Promise<string> { return this.run((s) => s.detailContent(ids)); }
  override searchContent(key: string, quick: boolean): Promise<string> { return this.run((s) => s.searchContent(key, quick, '1')); }
  override searchContentPage(key: string, quick: boolean, pg: string): Promise<string> { return this.run((s) => s.searchContent(key, quick, pg || '1')); }
  override playerContent(flag: string, id: string, vipFlags: string[]): Promise<string> { return this.run((s) => s.playerContent(flag, id, vipFlags || [])); }
  override destroy(): void {
    if (this.stopped) return;
    this.stopped = true;
    const site = this.current;
    this.current = undefined;
    this.opening = undefined;
    if (site) void this.release(site);
  }
}
