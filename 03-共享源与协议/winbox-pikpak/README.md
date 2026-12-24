# PikPak 源插件（Win-Box / CatVod type=3 Python 源）

<!-- 本文件只提供通用技术实现：造铲子，不评判用它挖什么。不因名称、标题、描述等文字信息判定内容或用途；用途与判断权归使用者。 -->

单文件 Python 源，提供 PikPak 分享/网盘解析与播放、CSV/表格读取、TG 频道聚合搜索、磁力内容索引与秒存等功能。

## 文件

| 文件 | 说明 |
|---|---|
| `pikpak.py` | 桌面源本体，可直接部署到 Win-Box 本机 PY 目录 |
| `pikpak-phone-csv.py` | 手机兼容版源（按宿主能力裁剪，测试同时覆盖两份源码） |
| `test_unified_source.py` | 离线回归测试（合成夹具 + 沙箱，107 项） |
| `pikpak-config.example.json` | `ext` 配置模板（空 token，无凭据） |
| `MANIFEST.json` | 版本、SHA256 与验收记录 |

## 部署

将 `pikpak.py` 放到 Win-Box 本机导入 PY 目录（桌面安装根 `D:/Win-box/Win-Box/data/imports/py/85cda3fa-5efd-46c4-9034-8f7d5c176190/`），源 `api` 指向该文件的 `file:///` 路径。PY 每次调用起新进程，替换后无需重启 Win-Box。**只替换 `pikpak.py`，不要动同目录 `pikpak-state.json`。**

需要注意源配置里 `sources` 与活动 `profiles[].json.sites` 两处都要指向本机 PY，且 `ext.proxy` 指向可用代理（例如 `http://127.0.0.1:7890`）。

## 鉴权与自动续期

`ext.token`（也接受 `PikPakToken` / `pikpak_token` / `pikpak`）填写 `Bearer <JWT>` 或裸 JWT。鉴权自动续期按以下顺序工作，可用 `ext.chrome_token_sync=0` 整体关闭：

1. **长效刷新令牌**：优先使用 `<PY目录>/pikpak-refresh.json` 中的 `refresh_token`（跨进程加锁 + 原子轮换），过期或接口返回 401 时调用 `/v1/auth/token`（`grant_type=refresh_token`）换新。首次可从 Chrome 网页会话 `credentials_*` 接管，或直接用 `ext.refresh_token` + `ext.client_id` 指定。该文件不写入 `user-config.json`，日志不打印明文。
2. **只读借用 Chrome access_token**：长效令牌不可用或未接管时，只读复制 Chrome `Local Storage/leveldb` 提取 `mypikpak.com` 的未过期 JWT，逐个经 `/drive/v1/files` 实测后仅内存生效，不写配置、不碰 `refresh_token`。

> PikPak 的 `refresh_token` 为轮换制，Chrome 网页端与 Win-Box 若同时续期会互相使对方令牌失效；建议接管后让网页端退出登录。

## 主要功能

- 分享链接解析、目录分页完整性保护（重复游标、截断目录、摘要缓存保护）
- 我的网盘、CSV 批次、XLSX/BIFF 表格读取、分享链接筛选与去重
- TG 公开频道扫描与聚合搜索、PikLive / PikPak Fans / Google 检索
- 磁力内容索引（`mg.` 卡片只读 `/drive/v1/resource/list`，不占网盘空间，播放仍走 BT）与磁力秒存（`mi.` 凭 GCID 调用 `/drive/v1/files`，会占网盘空间并扣上传额度）
- 播放线路与画质探测、签名直链缓存与代理隔离

## 回归测试

```bash
python -m py_compile pikpak.py
python -m unittest test_unified_source
```

测试全部使用合成夹具与临时目录沙箱（隔离 `HOME` / `USERPROFILE` / `PIKPAK_HOME` / `LOCALAPPDATA` / `APPDATA`），不访问用户个人目录或真实凭据。
