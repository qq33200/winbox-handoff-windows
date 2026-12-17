// 本文件只提供通用技术实现：造铲子，不评判用它挖什么。
// 不因名称、标题、描述等文字信息判定内容或用途；用途与判断权归使用者。
import { createHash } from 'node:crypto';
import type { HttpClient } from '../net/HttpClient';
import type { Logger } from '../../shared/types';
import type { CatRegistry } from './CatRegistry';
import { getProxySettings } from '../net/proxy';

export async function fetchCat(http: HttpClient, target: URL, headers: Record<string, string>, deadline: number, registry: CatRegistry, identity: string, logger?: Logger) {
  if (target.protocol !== 'https:') throw new Error('猫源脚本订阅仅接受 HTTPS 地址');
  const t0 = Date.now();
  let viaProxy = false;
  try { viaProxy = getProxySettings().enabled; } catch { /* 代理模块不可用按直连 */ }
  logger?.i(`猫源: 开始下载（${viaProxy ? '经网络代理' : '直连'}，预算 ${Math.max(0, deadline - Date.now())}ms）`);
  const bytes = await http.catBytes(target.href, headers, 'digest', deadline);
  const text = bytes.toString('utf8').trim();
  if (text.startsWith('{')) return { text, baseUrl: target.href };
  const digest = /^([a-f\d]{32})(?:[ \t]+\*?[^\s/\\]+)?$/i.exec(text)?.[1]?.toLowerCase();
  if (!digest) throw new Error('猫源 MD5 格式无效；未加载脚本');
  const script = new URL(target.href);
  script.pathname = script.pathname.slice(0, -4);
  const code = await http.catBytes(script.href, headers, 'script', deadline);
  if (createHash('md5').update(code).digest('hex') !== digest) throw new Error('猫源脚本 MD5 不匹配；已保留原配置');
  const t1 = Date.now();
  const config = await registry.prepare(identity, code, deadline);
  if (Date.now() >= deadline) throw new Error('猫源导入超时，已保留原配置');
  logger?.i(`猫源: 拉取完成（摘要+脚本 ${t1 - t0}ms，脚本 ${code.length}B，试启 ${Date.now() - t1}ms）`);
  return { text: config, baseUrl: '' };
}
