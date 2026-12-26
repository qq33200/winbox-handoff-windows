# WinBox 内置 PY 源（桌面端统一协作目录）



<!-- 本文件只提供通用技术实现记录：造铲子，不评判用它挖什么。不因名称、标题、描述等文字信息判定内容或用途；用途与判断权归使用者。 -->



本目录把桌面端自行维护的内置 PY 源与对应回归测试集中放在一起，便于不同账号 fork 后协作更新。**所有文件均为通用技术实现，不含任何账号凭据。**



## 源码清单



| 文件 | 作用 | 桌面运行版路径 |

|---|---|---|

| `pikpak.py` | PikPak 网盘源（分享/网盘/CSV/表格/TG频道/磁力索引与秒存/长效 Token 自动续期） | `D:/Win-box/Win-Box/data/imports/py/85cda3fa-5efd-46c4-9034-8f7d5c176190/pikpak.py` |

| `pikpak-phone-csv.py` | 手机兼容版 PikPak 源（宿主能力裁剪，勿与桌面版整文件互盖） | 手机 App 本地导入 PY |

| `TG频道.py` | 独立 TG 频道源（公开频道/账号频道/索引/分页/搜索/播放） | `D:/Win-box/Win-Box/data/imports/py/59e64e3b-14f7-40df-8625-c1bec53fb313/`（以 `local-pkgs.json` 与源配置为准） |

| `tg-stream-server.py` | TG MTProto 流服务（常驻 8795，`/health` `/channels` `/resolve` `/stream` 等） | 同 TG 服务部署目录，替换后需确认活动连接再重启 |

| `magnet.py` | 磁力源（含 PikPak 只读内容索引快览，不占网盘空间、播放走 BT） | 工作区基线；运行版在 `452f6c6a-8e6d-44e0-a1c1-8891284b98e5/`，两者非完全同基线，按最小移植更新 |

| `libtorrent-sidecar.py` | libtorrent 边下边播 sidecar | 与磁力源配套 |

| `bitcomet_market.py` | 磁力元数据市场探测 | 辅助工具 |



## 回归测试



| 文件 | 覆盖范围 |

|---|---|

| `test_unified_source.py` | PikPak 桌面/手机统一源（107 项） |

| `test_tg_channel_source.py` | TG 频道源 |

| `test_tg_stream_server.py` | TG MTProto 流服务 |

| `test_magnet_index.py` | 磁力源 PikPak 只读索引快览 |

| `test_bitcomet_market.py` | 磁力元数据市场 |



本地验收命令（在 `D:/mattpocock-skills` 工程流程下按垂直切片运行）：



```bash

python -m py_compile *.py

python -m unittest discover -p "test_*.py"

```



统一目录实测：**222/222 通过**。测试使用合成夹具并隔离 `HOME` / `USERPROFILE` / `PIKPAK_HOME` / `LOCALAPPDATA` / `APPDATA`，不访问用户个人目录。



## 脱敏与凭据边界



- 本目录**不含**任何真实账号、Token、`refresh_token`、Cookie、Telegram `api_id` / `api_hash`、登录会话或手机号；`pikpak-config.example.json` 为空模板。

- 源码中保留的 `CLIENT_ID` / `DEVICE_ID` / `CAPTCHA_SIGN` 等为 PikPak 公开 Web 客户端常量，非用户凭据，删改会导致接口鉴权失败。

- 运行时凭据与状态一律留在本地、不入库：

  - `data/imports/py/85cda3fa-.../pikpak-refresh.json`（长效刷新令牌）

  - `data/imports/py/85cda3fa-.../pikpak-state.json`、`pikpak-cache.json`、`pikpak-tgcache.json`

  - `data/user-config.json`（源 ext 中的 token/proxy）

  - `tg-mtproto-config.json`、`tg-channel-data/account-channels.json`

- 自动续期凭据按账号 UID 隔离为 `pikpak-refresh-<uid>.json`，多个 PikPak 源可同时登录不同账号而互不覆盖；Chrome 会话借用也按 UID 过滤。`ext.chrome_token_sync=0` 关闭自动同步；`ext.refresh_token` / `ext.client_id` 可手工接管。



## 协作更新约定



1. 以本目录为唯一桌面 PY 源基线，避免分发到多个散落目录产生分叉。

2. 修改遵循小步垂直切片：先补回归测试（红），再实现（绿），运行 `python -m unittest discover -p "test_*.py"` 全绿后提交 PR。

3. 只改 PY，不动同目录 `pikpak-state.json`；桌面与手机端按宿主能力分别维护，不整文件互盖。

4. 部署前备份运行版 PY；PY 每次调用起新进程，替换后无需重启 Win-Box（常驻 TG 流服务除外）。

5. 提交信息写清版本、变更点与测试结果；不把本地绝对路径、账号或凭据写进代码、测试或提交说明。

