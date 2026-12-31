# WeCom Peek · 企业微信未读消息悬停预览

> 鼠标停在未读会话上，**不点开、不触发已读**，就能先看完未读消息正文。

语言：**简体中文** | [English](README.en.md)

![platform](https://img.shields.io/badge/platform-Windows%2010%2F11%20x64-3B6CF6)
![python](https://img.shields.io/badge/python-3.11-3776AB?logo=python&logoColor=white)
![license](https://img.shields.io/badge/license-MIT-green)
![local only](https://img.shields.io/badge/data-100%25%20local-red)

<p align="center">
  <img src="docs/demo.gif" alt="悬停预览演示（假数据）" width="760">
</p>

---

## 为什么做这个

领导群里一发就是几十条。企业微信 PC 版只有"点进去才显示内容，点进去就对别人显示已读"。

这个工具让你**把鼠标停在未读会话上 0.35 秒**，旁边就弹出卡片，把这批未读消息的发送人、时间、正文一次列出来。看完再决定点不点——**全程不点开会话，对方那边不会出现"已读"**。

## 特性

- **悬停即预览**：OCR 只认鼠标下面那一行会话名，用来匹配本地库；卡片正文来自本地消息库，不是猜的
- **不触发已读**：不点击、不发送任何鼠标键盘事件、不注入企业微信
- **纯本地**：全部数据只在本机处理，**零网络请求**，不上传任何内容
- **快**：悬停停留后才按需点查正文，实测平均 **4.3ms**（最差 28ms）；空闲时后台每 0.5 秒只做一次 `stat`（0.2ms）
- **托盘桌面应用**：托盘图标 + 设置窗口（停留时间 / 卡片宽度 / 字号缩放 / 列表预览行 / 开机自启），有暂停开关
- **深色干扰少**：卡片置于最上层但不抢焦点（`WS_EX_NOACTIVATE`），鼠标移到卡片上保持显示
- **支持打包**：一条命令打成免安装 exe（约 250MB，自带 OCR 模型和运行环境）

## 效果

上面的动图是悬停预览的完整流程（假数据演示：悬停未读会话 → 加载正文 → 切到另一个会话 → 移开消失）。

| 预览卡片（示例数据） | 设置窗口 |
| --- | --- |
| ![card](docs/card_demo.png) | ![settings](docs/settings_demo.png) |

## 工作原理

完全不碰企业微信的界面逻辑，只做两件事：**看清鼠标下是哪一行** + **只读地解密本地消息库**。

```mermaid
flowchart LR
    subgraph UI["悬停识别（只读截屏）"]
        A[鼠标停在会话列表] --> B[PrintWindow 截取窗口]
        B --> C[OCR 认出鼠标下这一行<br/>会话名 / 预览 / 时间 / 红点未读]
        C --> D[与会话表模糊匹配]
    end
    subgraph DB["本地消息库（只读解密）"]
        W[企业微信 message.db + WAL] -. 后台每 0.5s 增量同步 .-> S[本地解密副本<br/>+ sidecar 索引]
        S --> G[按 会话+server_id 点查 message_id]
    end
    D --> E{是未读会话?}
    E -- 是 --> F[停留 ≥ 0.35s]
    F --> G --> H[主库按主键取正文] --> I[弹出预览卡片]
    E -- 否 --> I
```

几个关键设计：

1. **wxSQLite3 页解密**：企业微信 4.x 的 `session.db` / `message.db` 是 SQLite 页级 AES-128-CBC 加密（`page_key = MD5(raw_key ‖ LE32(page_no) ‖ "sAlT")`），实现见 [`app/dbcrypto.py`](app/dbcrypto.py)。
2. **密钥获取**：首次使用从 `WXWork.exe` 进程内存里扫描 16 字节 raw key，用第 1 页密文校验正确性（[`app/keyfind.py`](app/keyfind.py)），找到后缓存到本地 `data/key_store.json`，之后不再读进程内存。
3. **增量同步**：`message.db` 约 1.6M 行、1.1GB，后台绝不扫正文表。只解密小库 `session.db` 取未读状态，把 `message.db-wal` 的新帧叠加到本地明文副本，并维护一份 `(conversation_id, server_id) → message_id` 的 sidecar 索引（[`app/dbsource.py`](app/dbsource.py)）。
4. **按需取正文**：鼠标在同一会话停留满设定时间才查一次索引，再按主键取正文，毫秒级返回。
5. **行识别**：不写死任何界面坐标。每次截图先自动探测窗口里「导航栏 | 会话列表 | 聊天区」两条贯穿全高的竖直分隔线，把 OCR 限定在会话列表列内、光标所在高度的一条横带（约 ±62px×缩放，~0.1s）；带内文字按纵向聚成行，取离光标最近的一行，把行内第一行文字（会话名）拿去和本地会话表做归一化匹配（去后缀/去括号/前缀/相似度），匹配上的会话就是鼠标所在会话；未读状态和未读数直接取自数据库 `unread_conversation_table`，不依赖红点像素。DPI 缩放由列表列宽（240×缩放）自动推出，因此 100%/125%/150% 缩放、不同企业微信版本的侧栏宽度都能适配。

## 性能实测

测试环境：企业微信 PC 4.1.28，Windows 11，message.db 1,624,213 行 / 1.1GB。

| 项目 | 耗时 |
| --- | --- |
| 首次解密消息库基线 | ≈ 14–46s（取决于企业微信是否正在 checkpoint） |
| 首次建立 sidecar 索引（162 万行） | ≈ 18–34s |
| 之后每次启动 | 几秒（企业微信刚做过 checkpoint 时后台会重建一次基线，约 15–70s，期间旧数据仍可用） |
| 待机 CPU（未悬停） | ≈ 0.5% 单核（138MB 内存） |
| 鼠标划过列表 | 不截屏、不 OCR（0 次） |
| 停稳后识别一次（截屏 + 缓存分隔线 + 横带 OCR + 会话表匹配） | ≈ 0.2–0.35s，每个停留点只跑一次 |
| 停在会话上不动时的刷新 | 每 0.22s 仅截屏+像素指纹比对（约 15ms）；列表内容变了或每 2.5s 才重跑 OCR |
| 停留后取未读正文 | 平均 4.3ms，最差 28ms |
| 常驻内存 | ≈ 140MB |

## 快速开始

### 方式一：下载 exe（推荐给普通用户）

到 [Releases](../../releases) 下载最新附件（当前为 `WeComPeek-v0.1.2-win-x64.zip`），解压到**可写目录**（桌面、D 盘都行），双击 `WeComPeek.exe`。

- 首次运行约 1–2 分钟（取密钥 → 解密消息库 → 建索引），托盘菜单里能看到进度，完成后变为「运行中」
- 需要企业微信 PC 版已登录运行
- 无窗口，图标在任务栏右下角托盘（可能在 `^` 展开区里），右键有菜单
- 未签名程序可能被 SmartScreen / 杀毒软件拦截，需要手动放行（首次运行要读企业微信进程内存，容易被误判）

### 方式二：源码运行

```powershell
pip install -r requirements.txt
python app/wecom_peek.py
```

或双击 `start_wecom_peek.bat`。需要 Python 3.11（Windows x64）。

### 自己打包 exe

```powershell
pip install pyinstaller
python scripts/build_exe.py
# 产物：dist/WeComPeek/WeComPeek.exe
```

## 使用

- 把鼠标停在企业微信左侧会话列表的**未读**会话上，停留时间达到设定值（默认 0.35s）后右侧弹出卡片
- 鼠标移到卡片上卡片保持显示，移开约 0.7s 后消失
- 右键托盘图标：状态 / 暂停·恢复悬停预览 / 设置… / 打开数据目录 / 退出
- 设置项：悬停停留时间、卡片宽度、字号缩放、是否显示列表预览行、开机自动启动

## 隐私与安全

- **零网络**：代码里没有任何网络请求；`data/` 下所有内容只留在本机
- **不注入、不控制企业微信**：不发送鼠标键盘事件，不 hook，不改企业微信文件
- **数据目录**（程序同目录 `data/`）：
  - `key_store.json` — 本机消息库密钥（首次取到后缓存）
  - `work/<账号>/` — 解密后的本地副本与索引，约 1.2GB
  - `settings.json` / `app.log` — 设置与日志
- **分享/分发时不要带 `data/` 目录**：里面有你的密钥和解密后的聊天记录

## 常见问题

**首次启动很慢？**
正常，要做一次全量解密和索引（1–2 分钟），之后启动只需几秒。如果企业微信恰好在做 checkpoint，基线校验可能失败一次，程序会自动重试。

**会对我电脑或企业微信有风险吗？**
程序只读：读取企业微信窗口画面和本地数据库文件，首次运行扫描一次企业微信进程内存找密钥；不修改企业微信、不拦截消息、不联网。额外占用约 150–180MB 内存和 1.2GB 磁盘。

**支持哪些版本？**
目前只在 **企业微信 PC 4.1.28 / Windows 11 / 150% 缩放** 上完整验证过；列表区域坐标按窗口 DPI 换算（100%/125% 未实测）。企业微信大版本升级后数据格式或界面布局可能变化导致失效，欢迎提 Issue 反馈。

**非文字消息怎么显示？**
图片、表情、文件、语音等只显示类型占位，例如 `[图片]`、`[文件]`。

**为什么有的会话匹配不到？**
会话名被截断、带特殊后缀、或者 OCR 偶发识别错误时可能匹配不上；卡片会提示并显示列表预览行作为兜底。

**悬停完全没反应怎么办？**
先看右键托盘图标第一行「状态」是否显示 `运行中`（首次运行的取密钥/解密/建索引约 1–2 分钟，期间不会出正文）。如果已是 `运行中` 仍无卡片：右键托盘 →「诊断（导出窗口截图）」，`data\diag\` 会生成 `report.txt`（窗口尺寸、DPI、识别结果）和 `window.png`（整窗截图，可能含你的会话列表），把这两个文件发到 Issue 即可定位。常见原因是系统缩放比例、企业微信版本或侧栏宽度与验证过的 150% 布局不一致。

## 免责声明

- 本项目仅供**个人学习、研究与自用**，用于查看**自己账号**在本机上的未读消息。
- 请勿用于未经授权的访问、窃取他人数据或任何违法用途。
- 使用本工具可能违反企业微信的用户协议，由此产生的一切后果由使用者自行承担；作者不对数据准确性、可用性作任何保证。
- 企业微信是其权利人的商标，本项目与之无关。

## English

**WeCom Peek** is a Windows tray app for WeCom (WeChat Work) PC that previews unread messages on hover — without opening the conversation, so no read receipt is triggered. It OCRs only the hovered row to find the conversation, then reads the local encrypted message DB read-only and on demand. 100% local, no network, no injection. Tested on WeCom PC 4.1.28 / Windows 11. MIT license.

Read the full English documentation in [README.en.md](README.en.md).

## License

[MIT](LICENSE) © 2026 mino1917

如果这个小工具帮到了你，点个 ⭐ Star 就是最大的支持。
