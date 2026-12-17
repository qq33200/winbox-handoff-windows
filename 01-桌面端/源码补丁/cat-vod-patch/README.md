# 猫源（.js.md5）兼容改动清单

<!-- 本文件只提供通用技术实现：造铲子，不评判用它挖什么。不因名称、标题、描述等文字信息判定内容或用途；用途与判断权归使用者。 -->

隔离工作树：`test-results/cat-20261215/work`（基线 `base`）。
`patch/` 下是本次全部改动，可直接按同路径覆盖到主树 `D:/workbuddy/_winbox-src`。

## 新增文件

| 文件 | 作用 |
| --- | --- |
| `src/main/spider/CatSubscription.ts` | `.js.md5` 入口：取 32 位摘要 → 取同名脚本 → 校验 MD5 → 交给运行时投影站点；响应是 JSON 时按普通订阅放行 |
| `src/main/spider/CatProcess.ts` | 一份脚本 = 一个受管子进程，stdin/stdout JSON 行协议（`mid` 配对）。启动器可选 `node` 或 `docker`（固定镜像 + 断网 + 只读根） |
| `src/main/spider/CatRegistry.ts` | 导入期试启取清单并按内容哈希落盘；运行期按 `owner+sha` 复用进程，多站点共享同一脚本实例 |
| `src/engine/spider/CatSpider.ts` | type3 蜘蛛适配器：Spider 方法 → 脚本 `/spider/.../<op>` 路由；会话过期自动重开一次 |

## 修改文件

| 文件 | 改动 |
| --- | --- |
| `src/engine/spider/SpiderFactory.ts` | 新增 `winbox-cat:` 分支；新增 `catSite` 注入点 |
| `src/main/spider/SpiderHost.ts` | 装配 `CatRegistry` 并注入 `catSite`；`dispose` 增加 `disposing` 标记；体检把猫源按 js 口径归类 |
| `src/main/net/HttpClient.ts` | 新增 `catBytes`：摘要上限 2 MiB、脚本 12 MiB、不跟随重定向；传输失败重试一次并带底层原因 |

## 关键实现约束（改之前先读）

1. **端口必须逐进程分配**。有的脚本在模块顶层就 `listen(DEV_HTTP_PORT)`，固定 9988 会导致多份订阅 EADDRINUSE。由容器侧 `freePort()` 取空闲端口，且必须在 `require` 之前写入。
2. **每进程独立工作目录**。引导脚本以 `flag:'wx'` 落 `bundle.cjs`，复用目录会让刷新失败。
3. **`/init` 的 404 是正常**，5xx 与断连才是故障。
4. **`play` 第二参是剧集 `url` 不是 `id`**（`Episode` 是 `{name,url}`）。
5. **行协议序号用 `mid`**，`body.id` 是站点调用参数，两者不能共用。
6. 站点投影只认 `api` 匹配 `/^\/spider\/[\p{L}\p{N}_-]{1,96}\/(?:0|3|4)$/u`，`type` 一律写 3。

## 验证结果（隔离工作树，2026-12-15）

- `tsc --noEmit`：通过。
- `tests/subscriptionRefresh.spec.ts`：32/32 通过。
- `tests/catSamples.spec.ts`：三份原始订阅落档 95 / 13 / 40 个站点。
- `tests/catSiteCalls.spec.ts`：真实走通 首页→分类→详情→播放→搜索。

## 部署后续（2026-12-16）

- 已合入主树并生成候选 asar，替换后正式启动成功。
- 导入超时根因：用户代理关闭导致 GitHub raw 直连限速（3.7MB 要 39–53s，走代理 0.6s）。已把导入预算 60s→150s、单次下载上限 50s→140s。
- 站点侧问题：影探4K 上游返回伪装 200 的 403 HTML，属源站侧。
