# 包依赖使用情况盘点

- 日期：2026-12-10
- 对应 Issue：GitHub #4「盘点：包依赖使用情况」
- 分支：`research/package-usage`
- 方法：对仓库内所有 `requirements*.txt` / `pyproject.toml` / `package.json` / `build.gradle` 逐项做 import/require 检索，并沿 `aion-chat/main.py` 的启动导入链判断「硬启动依赖」还是「可延迟依赖」。
- 约束：本次只做审计，不改动生产代码。

---

## 0. 结论摘要（先看这里）

1. **没有纯粹的“声明未用”死依赖。** `aion-chat/requirements.txt` 里的 24 个包全部能在运行时代码中找到真实引用（`python-multipart` 是 FastAPI 的隐式依赖）。
2. **真正的裁剪障碍不是“没人用”，而是“在启动链顶层被 import”。** `main.py` 顶层会导入 `camera`、`voice`、`routes.music`、`routes.book`、`routes.fund`、`routes.homecoming`、`routes.chat`，从而把 `opencv-python`、`sounddevice`、`webrtcvad-wheels`、`pyncm`、`ebooklib`、`beautifulsoup4`、`lxml`、`akshare`、`chinese-calendar`、`cryptography`、`mcp` 变成**不装就无法启动**的硬依赖。要拆成 optional extras，必须先做函数内延迟导入 + 缺失降级。
3. **优先可选项（收益最大）**：`akshare`（连带 pandas/mini_racer/openpyxl 等）、`opencv-python`（单个 wheel 39 MB）、`pyncm`、`ebooklib + beautifulsoup4 + lxml`、`sounddevice + webrtcvad-wheels`、`edge-tts`、`google-auth[requests]`、`python-docx`、`pywin32`、`psutil`。
4. **Delete candidate 仅 `lxml`**：它只作为 BeautifulSoup 的解析器字符串出现（`book.py:120`），改为 `html.parser` 后即可删除，但需评估解析兼容性/性能。
5. **两个必须跟进的真实问题（与裁剪无关，但盘点时发现）**：
   - `vendor/`（离线安装源，119 个 wheel，共 291 MB）**缺少 `edge-tts` 和 `python-docx` 的 wheel**，而 `install.bat` / `一键安装环境.bat` / `离线安装环境.bat` 都使用 `--no-index --find-links vendor`。纯离线安装会在这两个包上失败。
   - `AionsHome-Visitor-Lounge/pyproject.toml` **把 `httpx` 只放在 test/dev extras 里**，但 `src/visitor_lounge/home_context_bridge.py:7` 和 `mobile_admin.py:8` 在运行时代码中直接 `import httpx`。安装 core 依赖运行会 ImportError（当前只因主环境/test 装过 httpx 而“碰巧能跑”）。
6. **版本固定情况堪忧**：`requirements.txt` 只有 `edge-tts==7.2.8`、`python-docx>=1.2.0,<2`、`websockets>=13`、`google-auth[requests]>=2.30,<3` 有约束，其余 20 个包完全不 pin。构建不可复现，升级易踩坑。

---

## 1. `aion-chat/requirements.txt`

### 1.1 硬启动依赖链（决定能否启动）

`main.py` 顶层导入（节选）：

```
main.py:21  from fastapi import FastAPI, WebSocket, WebSocketDisconnect
main.py:48  from camera import cam          # -> import cv2, numpy
main.py:49  from voice import voice         # -> sounddevice, webrtcvad, numpy
main.py:59  from routes import music        # -> pyncm
main.py:72  from routes import book         # -> ebooklib, bs4, lxml(parser)
main.py:77  from routes import fund         # -> akshare, chinese_calendar
main.py:107 from routes import homecoming   # -> cryptography
main.py:165 (routes/chat.py) from mcp_client import mcp_manager  # -> mcp
```

因此“功能未启用”并不等于“包可以卸载”：上述包缺失时，服务在 import 阶段就崩溃，而不是运行时优雅报错。

### 1.2 逐项审计表

> 类型：`runtime-hard` = 启动链路顶层 import；`runtime-lazy` = 函数内/条件内 import；`implicit` = 框架隐式需要；`platform` = 平台专用；`test-only` = 仅测试。

| 依赖 | 声明版本 | 运行时使用位置（file:line） | 支撑功能 | 类型 | 结论 | 风险 |
|---|---|---|---|---|---|---|
| fastapi | 未 pin | `main.py:21`；`routes/*.py` 全量 | Web API / SSE / WebSocket / 路由 | runtime-hard | **core keep** | 低。框架基石。 |
| uvicorn | 未 pin | `main.py:756`（`__main__` 启动）；`qq_social/worker.py:199` | ASGI 服务器 | runtime-hard（启动器） | **core keep** | 低。仅在直接运行入口时需要；作为部署服务器保留。 |
| httpx | 未 pin | `ai_providers.py:14`、`asr.py:11`、`memory.py:9`、`qq_social/transport.py:9` 等 | 所有出站 HTTP/AI 调用 | runtime-hard | **core keep** | 低。 |
| aiosqlite | 未 pin | `database.py:5`、`active_memory_search.py:14` 等 30+ 文件 | 异步 SQLite 持久化 | runtime-hard | **core keep** | 低。 |
| pydantic | 未 pin | `routes/capabilities.py:17`、`routes/book.py:18` 等几乎所有路由 | 请求/响应模型校验 | runtime-hard | **core keep** | 低。FastAPI 生态强绑定。 |
| python-multipart | 未 pin | 无直接 import；FastAPI 在注册 `File/Form/UploadFile` 路由时校验，见 `routes/album.py:5`、`routes/book.py:16`、`routes/chatroom.py:17`、`files/image_studio/music_station/qq_social/voice/wallpaper/repair_routes` | 文件上传 / 表单 | implicit | **core keep** | 低。缺了会在启动建路由时报错。 |
| Pillow | 未 pin | `album.py:15`、`chat_thumbnails.py:9`、`image_studio.py:15`、`doodle_board.py:20`、`theater_export.py:7`、`routes/gift.py:12` 等 | 缩略图、涂鸦板、相册、图片处理、导出 | runtime-hard | **core keep** | 低。用途极广。 |
| numpy | 未 pin | `voice.py:10`、`camera.py:9`、`phone_camera.py:17`、`routes/phone_camera.py:10` | 音频帧 / 图像数组 | runtime-hard | **core keep** | 低-中。与 camera/voice 绑定；`voice.py` 也用到。 |
| websockets | `>=13` | `asr.py:12`（DashScope 实时 ASR）、`qq_social/transport.py:10`、`home_assistant_events.py:92` | 实时语音识别、QQ 传输、HA 事件推送 | runtime-hard | **core keep** | 低。 |
| cryptography | 未 pin | `homecoming/crypto.py:10-12`、`homecoming/return_contracts.py:12-14`；`openclaw_weixin.py:214-215`（lazy） | 回家（Homecoming）端到端加密、微信回调解密 | runtime-hard | **core keep** | 低。安全相关，不建议删。 |
| mcp | 未 pin | `mcp_client.py:16-20`；`mcp_servers/home_assistant_server.py:17`；`taobao_native_mcp.py:15`；`taobao_shopping.py:16-18`；`lounge_visit.py:15` | MCP 集成：智能家居、淘宝、Luckin、访客会客室 | runtime-hard | **core keep（当前）**；可重构为 optional | 中。`routes/chat.py`、`routes/taobao.py` 顶层依赖 `mcp_client`，不延迟导入就无法可选。 |
| opencv-python | 未 pin | `camera.py:9`；`phone_camera.py:16`；`routes/phone_camera.py:9` | 摄像头采集/解码/编码/绘图；`VideoCapture`+`CAP_DSHOW` 桌面摄像头、`imencode/imdecode`、`putText/rectangle/addWeighted` | runtime-hard | **optional extra** | 中-高。单 wheel 39 MB；`VideoCapture` 无法用 Pillow 直接替代。需把 `camera.py` 的 `import cv2` 改为延迟/降级。 |
| sounddevice | 未 pin | `voice.py:12`；`sd.InputStream` 于 `voice.py:264` | 麦克风采集、语音唤醒/通话 | runtime-hard | **optional extra** | 中。`voice.py` 顶层 import；缺失时整个服务起不来。vendor 有 Windows wheel。 |
| webrtcvad-wheels | 未 pin | `voice.py:14`；`webrtcvad.Vad` 于 `voice.py:47` | WebRTC VAD 语音活动检测 | runtime-hard | **optional extra** | 中。与 `sounddevice` 成对出现，仅 `voice.py` 使用。 |
| pyncm | 未 pin | `music.py:8-10`；`music_station.py:439`（lazy） | 网易云音乐搜索/详情/音频代理 | runtime-hard | **optional extra** | 中。`routes/music.py` 顶层经 `from music import ...` 拉入。 |
| akshare | 未 pin | `fund.py:14` | 基金持仓数据拉取 | runtime-hard | **optional extra**（收益最高的裁剪目标） | 高。自身 wheel 仅 1.1 MB，但连带 `pandas`（9-11 MB/版本）、`mini_racer`、`openpyxl`、`xlrd`、`curl_cffi`、`requests`、`tabulate`、`tqdm`、`lxml` 等（见 `vendor/`）。 |
| chinese-calendar | 未 pin | `fund.py:15`；`is_workday` 于 `fund.py:56` | 基金交易日判断 | runtime-hard | **optional extra**（与 fund 同组） | 低。很轻；可用「stdlib `weekday()` + 内置节假日表」替代，但需维护节假日数据。 |
| ebooklib | 未 pin | `book.py:9-10` | EPUB 解析（陪伴阅读） | runtime-hard | **optional extra** | 中。`routes/book.py:23` 顶层 `from book import ...`。 |
| beautifulsoup4 | 未 pin | `book.py:11` | EPUB 内 HTML/XHTML 提取 | runtime-hard | **optional extra** | 中。与 ebooklib 成组。 |
| lxml | 未 pin | `book.py:120`：`BeautifulSoup(raw_html, 'lxml')` | 仅作为 BeautifulSoup 解析器 | runtime-hard（解析时才真正需要） | **delete candidate** | 中。改为 `html.parser` 即可删除 lxml，但需回归 EPUB XHTML 解析；lxml wheel 约 3.9 MB。 |
| python-docx | `>=1.2.0,<2` | `theater_export.py:74-78`（函数内 lazy） | 剧场记录导出 DOCX | runtime-lazy | **optional extra** | 低。已延迟导入；**但 vendor 缺 wheel，离线安装会失败**。 |
| edge-tts | `==7.2.8` | `tts.py:392`（`_request_edge_tts_audio` 内 lazy） | Edge TTS 音色合成（免费 TTS 通道） | runtime-lazy | **optional extra / needs-verification** | 中。已 pin 且已延迟导入；**vendor 缺 wheel**，离线安装失败。TTS 还有 MiniMax/硅基流动通道可降级。 |
| google-auth[requests] | `>=2.30,<3` | `ai_providers.py:662`、`ai_providers.py:671`（Vertex 认证，函数内 lazy） | Google Vertex AI 提供方 | runtime-lazy | **optional extra** | 低。仅 Vertex 通道使用；删除后该 provider 不可用，可按 provider 分组安装。 |
| pywin32 | 未 pin | `activity.py:169`、`190-191`、`324`、`525-526`（均在函数内且 `try/except ImportError`） | Windows 前台窗口/PC 活动采集 | runtime-lazy + platform | **optional extra（Windows）** | 低。已经是“缺失即禁用”的优雅降级；部署文档也单独提示 `pip install pywin32`。 |
| psutil | 未 pin | `activity.py:274`（try/except 降级）、`repair_routes.py:132`、`repair_worker.py:33`、`scheduled_home.py:10` | PC 活动兜底、维修室重启、定时实例检测 | runtime-lazy | **needs-verification**（可作 optional extra） | 中。维修室/`--scheduled` 模式依赖它；缺失时这些功能报错而非降级。 |

### 1.3 使裁剪有风险的 import 模式

- **顶层批量 import**：`camera.py:9` `import cv2, httpx, numpy as np, aiosqlite`；`voice.py:10-14` 顶层 `numpy/sounddevice/webrtcvad`；`fund.py:13-15` 顶层 `aiosqlite/akshare/chinese_calendar`；`book.py:9-11` 顶层 `ebooklib/bs4`；`music.py:8-10` 顶层 `pyncm`。这些直接决定“不装不能启动”。
- **函数内延迟导入（这些已经是安全的）**：`theater_export.py:74`（docx）、`tts.py:392`（edge_tts）、`ai_providers.py:662/671`（google.auth）、`music_station.py:439`（pyncm 歌词）、`openclaw_weixin.py:214`（cryptography）、`activity.py` 全部 pywin32 / psutil。
- **`try/except ImportError` 优雅降级**：`activity.py:168-173`（win32gui 缺失则禁用采集）。**只有 pywin32 做了这套保护**；其余重依赖都没有。
- **无 `importlib.import_module` / `__import__` 动态加载**（`activity.py:198` 的 `__import__('os')` 是标准库，和依赖裁剪无关）。
- **框架隐式依赖**：`python-multipart` 无 import，但 FastAPI 建 `File/Form` 路由时强校验，属于“看不见的硬依赖”。

### 1.4 版本固定 / 体积成本

- 未 pin 的 20 个包使 `pip install -r` 结果随日期漂移。
- `vendor/` 共 119 个 wheel、291 MB。关键体积：`opencv_python` 39 MB、`pandas` 9-11 MB/版本、`numpy` 12-13 MB/版本、`pywin32` 9.1 MB/版本、`cryptography` 3.7 MB、`lxml` 3.9 MB；`akshare` 本体小但把 pandas 全家桶拖进来。
- `vendor/` 缺口：`edge-tts`、`python-docx` 无 wheel；`pytest`/`jinja2` 也不在其中（后者属于 Visitor 独立环境，属正常）。

---

## 2. `Connor-BrowserTool/package.json`

| 依赖 | 版本 | 运行时使用位置 | 支撑功能 | 类型 | 结论 | 风险 |
|---|---|---|---|---|---|---|
| playwright | `^1.52.0`（lock 实际 1.60.0） | `src/browser.js:1` `import { chromium } from "playwright"`；`src/server.js:5` 经 `browser.js` 使用 | Connor 独立浏览器自动化服务（只读/互动模式） | runtime | **core keep** | 低-中。`package-lock.json` 已提交并锁定 1.60.0；但 Playwright 还需 `playwright install chromium` 下载浏览器二进制，安装体积大、CI/离线成本高。 |

- 无 devDependencies；`npm start` -> `src/server.js`；`install:browsers` 单独装 Chromium。
- 结论：依赖声明干净、无冗余，保持不变。

---

## 3. `Connor-Codex/package.json`

| 依赖 | 版本 | 运行时使用位置 | 支撑功能 | 类型 | 结论 | 风险 |
|---|---|---|---|---|---|---|
| @openai/codex | `0.167.0`（精确 pin） | `aion-chat/ai_providers.py:1429-1431`：优先查找 `Connor-Codex/node_modules/@openai/codex/bin/codex.js`；`ai_providers.py:1439` 再回退到全局 `npm root -g` | Codex 聊天/生图管线（`config.py:139` 默认 provider 即 `codex`） | runtime（CLI 依赖） | **core keep / needs-verification** | 中。依赖本身确实被 Python 侧消费；但本仓库 **只跟踪了 `Connor-Codex/package.json`**，`package.json` 指向的 `server.js`、`auto-responder.js` 均不在版本库（`git ls-files Connor-Codex` 只有 package.json）。需确认 Connor 服务端代码是否由部署流程生成/另有来源。 |

- 这是一个“安装 Codex CLI 的载体 package.json”，不是本仓库内可独立运行的应用。
- `@openai/codex` 体积/传递依赖较大（Codex CLI 自带运行时），但属于 Codex 功能刚需，且已精确 pin。

---

## 4. `AionsHome-Visitor-Lounge/pyproject.toml`（额外发现的 Python 清单）

| 依赖 | 声明 | 运行时使用位置 | 支撑功能 | 结论 | 风险 |
|---|---|---|---|---|---|
| cryptography | `>=42.0` | `src/visitor_lounge/admin_app.py:15`、`oauth_repository.py:14`、`security.py:13`、`settings.py:9`（`Fernet`） | OAuth token / 设置加密 | **core keep** | 低。 |
| fastapi | `>=0.135.0,<1` | `visitor_app.py:10`、`admin_app.py:16` 等 | 访客会客室 Web 服务 | **core keep** | 低。 |
| jinja2 | `>=3.1.0,<4` | `admin_app.py:20`、`visitor_app.py:14`（`Jinja2Templates`） | 页面模板 | **core keep** | 低。 |
| mcp | `>=2.0.0,<3` | `mcp_app.py:7`、`mcp_auth.py:3-4`、`oauth_provider.py:9` | 远程 MCP 访客接入 / OAuth | **core keep** | 低。注意主服务 vendor 里是 `mcp 1.27.0`，两者环境需分开。 |
| tiktoken | `>=0.12.0` | `prompts.py:9`、`:73-74`（`o200k_base`） | 上下文 token 计数 | **core keep** | 低。 |
| tzdata | `>=2025.2` | 无直接 import；`admin_app.py:13`、`settings.py:7` 用 stdlib `zoneinfo`，Windows 需 `tzdata` 提供 IANA 库 | 时区数据（Windows） | **core keep（平台数据包）** | 低。 |
| uvicorn | `>=0.41.0,<1` | 源码无 import；`scripts/supervisor.ps1:67-68` 以 `-m uvicorn ...:factory` 启动 | ASGI 服务器 | **core keep（运行器）** | 低。 |
| httpx | 只在 `[test]`/`[dev]` extras | `home_context_bridge.py:7`、`mobile_admin.py:8` **运行时代码**直接 import | 调用主家/移动管理的 HTTP 客户端 | **needs-verification（疑似漏声明）** | 中。应按运行时依赖移入 core dependencies。 |
| pytest | `[test]`/`[dev]` | `tests/*` | 测试 | **test-only** | 低。 |

---

## 5. `AionApp/app/build.gradle`（Android，超出重构范围，仅记录）

| 依赖 | 版本 | 使用位置 | 支撑功能 | 结论 |
|---|---|---|---|---|
| org.tensorflow:tensorflow-lite | 2.17.0 | `YamnetClassifier.java:5-6,39` | YAMNet 环境音分类 | **core keep**（Android） |
| files('libs/sherpa-onnx-1.13.8.aar') | 本地 AAR | `LocalAsrBridge.java:9`（`com.k2fsa.sherpa.onnx.*`） | 设备端中英 ASR | **core keep**（Android） |
| kotlin-stdlib | 1.9.10 | Kotlin 源码隐式运行时 | Kotlin 支持 | **core keep** |
| androidx.appcompat:appcompat | 1.6.1 | `LauncherActivity.java:11`、`WebViewActivity.java:43`、`HomecomingActivity.java:22`、`WidgetRecordActivity.java:14` | Activity/AppCompat 主题 | **core keep** |
| androidx.webkit:webkit | 1.8.0 | 32 个 Java 文件使用 `android.webkit.*` | WebView 桥接与现代化 WebView | **core keep** |
| com.squareup.okhttp3:okhttp | 4.12.0 | `AionPushService.java:47`、`AionAccessibilityService.java:36`、`AutoRouteManager.java:17` 等 | 推送/网络 | **core keep** |
| org.bouncycastle:bcprov-jdk18on | 1.78.1 | `HomecomingKeyStore.java:7`、`HomecomingReturnPackageBuilder.java:3`、`miband/MiBandCrypto.java:3-6` | Base64、EC 曲线（回家包 / 手环加密） | **core keep** |
| junit:junit | 4.13.2 | `app/src/test/**` | 单元测试 | **test-only** |
| org.json:json | 20240303 | `app/src/test/**` | 测试用 JSON | **test-only** |

Android 侧无“声明未用”项；`packagingOptions` 显式排除了 sherpa 的 c/cxx JNI so，属于按 ABI 精简，已有意控制体积。**按约定不做进一步裁剪建议。**

---

## 6. 建议的 core / optional extras 拆分

> 前提：**先完成“延迟导入 + 缺失降级”改造**，否则把这些包挪出 core 会直接把服务启动打挂。改造点见 6.2。

### 6.1 目标拆分

**core（始终安装）**

```
fastapi
uvicorn
httpx
aiosqlite
pydantic
python-multipart
Pillow
numpy
websockets
cryptography
mcp                # 待 routes/chat.py、routes/taobao.py 延迟导入后可下放
psutil             # 若要保留维修室/定时实例检测
```

**optional extras（按功能安装）**

| extra 组 | 包 | 对应功能 |
|---|---|---|
| `camera` | opencv-python | 摄像头/手机摄像头 |
| `voice` | sounddevice, webrtcvad-wheels | 语音唤醒/半双工通话 |
| `music` | pyncm | 网易云音乐点歌 |
| `finance` | akshare, chinese-calendar | 基金持仓监控 |
| `reading` | ebooklib, beautifulsoup4, lxml | 陪伴阅读 EPUB |
| `export` | python-docx | 剧场记录 DOCX 导出 |
| `tts-edge` | edge-tts==7.2.8 | Edge 免费 TTS 通道 |
| `vertex` | google-auth[requests] | Vertex AI 提供方 |
| `windows` | pywin32 | Windows PC 活动采集 |

**node（各自独立，不合并）**

- `Connor-BrowserTool`: `playwright`（+ `playwright install chromium`）
- `Connor-Codex`: `@openai/codex@0.167.0`（Codex CLI 载体）

**delete candidate**

- `lxml`：仅在 `book.py:120` 作为 bs4 解析器；改成 `BeautifulSoup(raw_html, "html.parser")` 后可删除。**不要直接删**，先做 EPUB 解析回归。

### 6.2 让 optional extra 真正可选的改造清单

| 依赖 | 当前硬依赖位置 | 改造方式 |
|---|---|---|
| opencv-python | `camera.py:9`（被 `main.py:48` 导入） | 顶部 try/except 或函数内 import；无 cv2 时禁用摄像头路由并返回明确提示 |
| sounddevice / webrtcvad-wheels | `voice.py:10-14`（被 `main.py:49` 导入） | 同上；无音频库时禁用语音通话/唤醒 |
| pyncm | `music.py:8-10`（被 `routes/music.py:7` 导入） | 函数内 import；搜索/推流端点返回 503 |
| akshare / chinese-calendar | `fund.py:13-15`（被 `routes/fund.py` 导入） | 函数内 import；基金功能开关关闭时不加载 |
| ebooklib / beautifulsoup4 / lxml | `book.py:9-11`（被 `routes/book.py:23` 导入） | 函数内 import；书籍上传/解析端点降级 |
| mcp | `routes/chat.py:165`、`routes/taobao.py:9` 顶层 | 改为函数内 `mcp_manager` 获取，或统一 feature flag |

### 6.3 优先级建议

1. **先修两个真 bug**（不影响架构）：补齐 vendor 的 `edge-tts` / `python-docx` wheel；把 Visitor 的 `httpx` 移入 core dependencies。
2. **再拆 `finance` 与 `camera`**：收益最大（akshare 全家桶 + opencv 39 MB），且功能边界清晰。
3. **然后 `voice`、`music`、`reading`**。
4. **最后处理 `mcp`、`cryptography`、`psutil`**：它们与核心交互较深，需更多回归。

---

## 7. 风险与待验证清单

- [ ] `Connor-Codex` 只有 `package.json` 被跟踪，`server.js` / `auto-responder.js` 缺失：确认 Connor 服务端代码来源与部署方式（`ai_providers.py:1429` 的本地 CLI 查找依赖 `node_modules` 已由 `npm install` 生成）。
- [ ] `vendor/` 离线源缺 `edge-tts`、`python-docx` wheel：确认 `离线安装环境.bat` 是否会在纯离线场景失败。
- [ ] Visitor `pyproject.toml` 的 `httpx` 仅在 test/dev extras：确认生产安装命令是否会漏装。
- [ ] `lxml` 若删除，需回归 EPUB 中不规范 XHTML 的解析。
- [ ] `requirements.txt` 大量未 pin：建议后续补 lock（`pip-compile` / `uv lock`）或至少给核心包加上下界。
- [ ] 主服务 `mcp` 为 `<3` 未限制（实际 vendor 1.27.0），而 Visitor 声明 `>=2.0.0,<3`；确认两者 API 差异与部署隔离。
