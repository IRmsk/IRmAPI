# IRmAPI

**网页版反代网关**：把豆包、DeepSeek、通义千问的网页端会话**反向代理**成一套标准 `/v1/chat/completions` 接口。不用申请任何 API Key，用浏览器登录后的 Cookie 就能在本地跑起一个 OpenAI 兼容服务，任何客户端、SDK、Dify / LobeChat / NextChat 直连即可。

请求进来后由网关自己拼装网页端要的请求（Cookie、设备指纹、签名、SSE 事件流），再把网页端返回的私有格式翻译成 OpenAI 格式吐回去。模型名决定走哪家的反代通道。

官方 API 直连（火山方舟 / 百炼 / DeepSeek API）是**可选兜底**——配了对应 Key 才启用，不配就纯反代。网页版通道默认关闭，需要 `ALLOW_WEB_PROVIDERS=1` 显式开启。

```
你的客户端（任何 OpenAI 兼容工具 / SDK / Dify / LobeChat / NextChat...）
        │  POST /v1/chat/completions  （标准 OpenAI 格式，支持流式）
        ▼
   IRmAPI 网关  ── 按模型名路由 ──►  豆包网页版（免 Key，浏览器 Cookie）
        │                                   豆包火山方舟（官方 API，有免费额度）
        │                                   DeepSeek（网页版免 Key / 官方 API）
        │                                   通义千问 Qwen（网页版免 Key / 百炼）
        │                                   任意 OpenAI 兼容上游（Kimi / 硅基流动 / Ollama...）
        ▼
  返回标准 OpenAI 格式响应（流式 / 非流式）
```

## 通道

| 通道 | 模型名示例 | 凭据 | 特点 |
|---|---|---|---|
| **豆包网页版**（逆向，免 Key） | `doubao-web` / `doubao` / `doubao-free` | 浏览器 Cookie（`DOUBAO_COOKIE_1`） | 免费、与网页版同额度；逆向接口，对方改版可能失效 |
| **豆包火山方舟**（官方） | `doubao-seed-...` / `ark-*` | API Key（`ARK_API_KEY`） | 稳定、合规，lite 模型每天有免费 token 额度 |
| **DeepSeek** | `deepseek-chat` / `deepseek-reasoner` | `DEEPSEEK_COOKIE_1..N` / `DEEPSEEK_TOKEN` / `DEEPSEEK_API_KEY` | 网页版免 Key，官方 API 按量兜底；多 Cookie 自动轮询 |
| **通义千问 Qwen** | `qwen-turbo` / `qwen-plus` / `qwen-max` / `qwen-long` | `QWEN_COOKIE_1`（免 Key）或百炼 `QWEN_API_KEY` | 网页版免 Key 逆向；官方免费额度兜底 |
| **通用 OpenAI 兼容** | `kimi-*` / `glm-*` / `moonshot-*` / `compat-*` | `COMPAT_BASE_URL`(需带 `/v1`) + `COMPAT_API_KEY` | 把 Kimi / 智谱 / 硅基流动 / 本地 Ollama 统一进来 |

## 快速开始

```bash
# 1. 安装依赖（Python 3.9+）
pip install -r requirements.txt

# 2. 配置：AUTHORIZATION 必填，为空会拒绝启动
cp .env.example .env

# 3. 启动（默认 127.0.0.1:5005，只监听本机）
python app.py

# 4. 打开控制台，在「凭据」页粘贴 Cookie，保存即生效
#    http://127.0.0.1:5005/console
```

不想手动编辑 `.env`，可以直接生成一份带随机授权码的配置：

```bash
python - <<'EOF'
import secrets, pathlib
p = pathlib.Path('.env')
p.write_text(f"AUTHORIZATION={secrets.token_urlsafe(24)}\nALLOW_WEB_PROVIDERS=1\n")
p.chmod(0o600)
print(p.read_text())
EOF
```

其余凭据全部在控制台网页里填，不用碰文件。

## 控制台（Web UI）

浏览器打开 **<http://127.0.0.1:5005/console>**，五个页签，手机与桌面都能正常用（窄屏自动切底部导航）：

- **概览**：运行时长 / 请求量 / 成功率 / **Token 用量** / 平均延迟与 P95 / 首字时间；五通道状态与**一键自检**；安全策略；可用模型；最近请求流水
- **对话**：在线 Playground。模型下拉按通道分组并标出不可用原因，支持自定义模型名；流式输出、**随时停止**、重新生成、逐条复制；Markdown / 代码块 / 表格渲染；多会话本地保存；每条回答显示 token 与耗时
- **凭据**：选配置项 → 粘贴 → 保存即写入 `.env` 并热生效。Cookie 支持 **Header String / Netscape 导出 / JSON 数组**三种格式，自动归一化
- **日志**：内存环形缓冲，按级别筛选，含凭据的行自动截断
- **接入**：curl / Python / Node.js 示例一键复制，常见错误对照表

上游被风控时，对话页顶部会出现**冷却倒计时横幅**并自动禁用发送，避免反复重试把封禁时间越拖越长；确认账号恢复后可手动解除。

> 控制台为单文件零外部依赖（内联 CSS/JS），无 CDN、无数据库，离线可用。
> 支持 `#chat` `#creds` `#logs` 等锚点直达，浏览器前进后退正常。
> 设了 `CONSOLE_KEY` 时，`/api/*` 需要 `X-Console-Key`，页面会自动弹口令输入框。

### 控制台 API

| 接口 | 用途 |
|---|---|
| `GET /api/status` | 通道 / 模型目录 / 指标 / 健康 / 安全策略 |
| `POST /api/env` | 写凭据（白名单键，0600 原子替换，热生效） |
| `POST /api/test` | 通道连通性自检，真发一句话 |
| `GET /api/logs` | 运行日志（可按级别筛选） |
| `POST /api/health/clear` | 解除某通道的限流冷却 |
| `POST /api/stats/reset` | 指标清零 |
| `POST /api/reload` | 重新加载 `.env` |

## 运行方式

### Termux（安卓手机，纯源码）

```bash
pkg install python git -y
git clone https://github.com/IRmsk/IRmAPI.git && cd IRmAPI
pip install -r requirements.txt
python app.py
```

手机浏览器打开 `http://127.0.0.1:5005/console`。

> `requirements.txt` 用纯 `uvicorn`（不带 `[standard]`），因为 `uvloop` / `httptools` 在安卓上要现场编译。
> 若 `pydantic-core` 没有对应安卓轮子，可从 TUR 取预编译包安装，文件名不要改。

### Docker

```bash
docker build -t irmapi .
docker run -d --name irmapi -p 5005:5005 --env-file .env irmapi
```

### Windows 桌面窗口（可选）

`python desktop.py` 用系统 WebView2 开一个原生窗口装控制台；`build.bat` 可用 PyInstaller 打成单文件 exe。桌面版额外提供「软件内一键登录」，登录窗口关闭后自动抓 Cookie 写入 `.env`（该按钮只在桌面版里出现，浏览器访问时不显示）。

局域网其它设备访问时，把 `HOST` 改成 `0.0.0.0` 并务必设好 `AUTHORIZATION`，客户端 base_url 指向 `http://<运行设备IP>:5005/v1`。

## 认证（Authorization）

默认只有一种用法：

**服务端账号池**——`.env` 里设 `AUTHORIZATION=你的授权码`（多个用逗号分隔），客户端把这个授权码当 API Key 用。网关从服务端凭据池（`DOUBAO_COOKIE_1..N` / `DEEPSEEK_COOKIE_1..N` / `ARK_API_KEY` 等）挑账号，支持多账号轮询。

`AUTHORIZATION` 以外的任何 Key 一律 401，网关不会替你转发匿名请求。令牌比对用 `hmac.compare_digest`，不提前返回。

另一种用法**默认关闭**：客户端直传自己的凭据。需要时设 `ALLOW_CLIENT_CREDENTIALS=1`——适合自己多设备共用，不适合公开部署。

## 安全与限流

| 配置项 | 默认值 | 说明 |
|---|---|---|
| `AUTHORIZATION` | 空（**为空拒绝启动**） | 网关授权码，唯一凭证 |
| `ALLOW_CLIENT_CREDENTIALS` | `0` | 是否允许客户端直传凭据；关闭时非授权码直接 401 |
| `ALLOW_WEB_PROVIDERS` | `0` | 网页版反代总开关（填了网页版 Cookie 会自动置 1） |
| `RATE_LIMIT_RPM` | `60` | 每客户端 IP 每分钟最多请求数，`0` 关闭 |
| `MAX_CONCURRENT` | `8` | 同时进行的上游调用上限，超了直接 429 |
| `CONSOLE_KEY` | 空 | 控制台口令，设置后 `/api/*` 需要 `X-Console-Key` |
| `HOST` | `127.0.0.1` | 默认只监听本机 |
| `IRMAPI_ENV_FILE` | 项目根 `.env` | 指定配置文件路径（安卓上指向可写目录） |

## 获取各通道凭据

### 豆包网页版

1. 浏览器登录 <https://www.doubao.com/chat/>
2. 用 Cookie 导出插件（如 Cookie-Editor）导出，或 F12 → 网络 → 发一句话 → 找 `completion` 请求 → 复制 cURL 取 Cookie
3. 整段粘到控制台「凭据」页的 `DOUBAO_COOKIE_1`，保存

三种导出格式都能直接粘，网关会自动转成请求头格式。推荐用完整 Cookie（含 `sessionid`、`ttwid`、`uid_tt` 等），稳定性最好。

> **Cookie 等同于账号钥匙**：不要贴到聊天、issue、截图或任何公开地方。一旦泄露，立刻去「设置 → 账号与安全 → 登录设备管理 → 退出所有设备」作废重登。

### DeepSeek

- **网页版免 Key**：登录 <https://chat.deepseek.com> → 导出 Cookie 填 `DEEPSEEK_COOKIE_1`（可填 `..2..N` 多账号轮询）；也可直接填 `DEEPSEEK_TOKEN`
- **官方 API**（按量兜底）：<https://platform.deepseek.com> 创建 Key 填 `DEEPSEEK_API_KEY`

### 通义千问 Qwen

<https://bailian.console.aliyun.com> 开通百炼 → 创建 API-KEY → 填 `QWEN_API_KEY`。新用户有免费 token 额度。

## 风控与排查

### `710022002`（当前服务访问频繁）

这是**账号维度**的风控，不是代码问题：HTTP 返回 200，但 SSE 里 `event_type=2005` 携带 `message: block`。网关会把它翻译成 429 并进入 3 分钟冷却，期间不再打上游。

1. **先等**。分钟级到小时级都可能，期间反复重试只会延长封禁
2. 去网页版手动发一句，能正常回复说明账号已恢复
3. 恢复后仍被 block，多半是**签名被判为伪造**：从浏览器任意 `completion` 请求的 URL 里取真实值填进控制台
   ```
   DOUBAO_MS_TOKEN=...
   DOUBAO_A_BOGUS=...
   DOUBAO_DEVICE_ID=...
   DOUBAO_WEB_ID=...
   DOUBAO_FP=...
   ```

### 设备指纹为什么要稳定

真实浏览器里 `device_id` / `web_id` / `fp` 几个月不变。如果每次进程重启都随机生成，上游看到的就是「同一账号不停换新设备」——典型风控信号。

网关把这几个值持久化在 `.env` 同目录的 `.irmapi_device.json`（0600，不含任何凭据），长期复用；`web_tab_id` 一个进程固定一个。显式配置的环境变量优先级最高。

### 其它错误

| 现象 | 原因与处理 |
|---|---|
| `user invalid` | Cookie 过期，重新登录并更新 |
| `401` | 客户端 Key 不对，要用 `AUTHORIZATION` 的值，不是 Cookie |
| `429 请求过于频繁` | 网关侧限流，等 `Retry-After` |
| `502 没有文本内容` | 上游 200 但无文本，多为风控静默拦截或协议改版；日志里会打印未识别事件样本 |

## 模型路由规则

| 模型名 | 走哪个通道 |
|---|---|
| `doubao-web` / `doubao-free` / `web-*` | 豆包网页版 |
| `ark-*` / `doubao-ark-*` | 火山方舟官方 |
| `doubao-*` | 配了 `ARK_API_KEY` 走方舟，否则回落网页版 |
| `deepseek-*` | DeepSeek（官方 Key 优先，网页版需开 web 开关） |
| `qwen-*` | 通义千问（百炼优先，网页版需开 web 开关） |
| `kimi-*` / `glm-*` / `moonshot-*` / `compat-*` | 通用兼容上游 |

控制台的模型下拉直接复用这套路由逻辑，显示的通道就是实际会走的通道。

## 测试

```bash
python -m pytest tests/ -q     # 83 项
```

覆盖鉴权与限流、SSE 跨包拼接、Cookie 三格式归一化、`.env` 原子写入与脏行清理、设备指纹持久化、风控错误映射、指标与健康状态、控制台各接口，以及打真实本地 mock 上游的端到端流式链路。

## 已知限制

- **网页版反代依赖对方当前的反爬与接口结构**：服务方随时可能调整导致失效，这是反代类项目的固有代价。要长期稳定就走官方 Key 直连通道
- 豆包网页版通道暂不支持图片 / 文件上传
- Token 数为估算值（中文按字、其余约 4 字符一 token），网页版上游不返回真实 usage
- 逆向接口仅供个人学习与自用，请勿商业化、勿大规模对外提供服务

## 项目结构

```
IRmAPI/
├── app.py                 # 启动入口
├── server.py              # FastAPI 网关（路由 / 鉴权 / 限流 / 流式 / 控制台 API）
├── desktop.py             # 可选：Windows 原生窗口 + 软件内一键登录
├── build.bat / IRmAPI.spec# 可选：PyInstaller 打包 exe
├── setup_pydroid.py       # 可选：Pydroid 3 一键装依赖并启动
├── run.sh / Dockerfile    # 启动脚本与容器
├── console/
│   └── index.html         # 控制台（单文件，内联 CSS/JS，零外部依赖）
├── gateway/
│   ├── config.py          # .env 配置与热重载
│   ├── envstore.py        # 凭据写入（白名单 / 原子替换 / Cookie 归一化 / 脏行清理）
│   ├── routing.py         # 模型名 -> 通道
│   ├── tokens.py          # 严格鉴权与账号池（常量时间比对）
│   ├── limiter.py         # 每客户端 RPM 与上游并发闸门
│   ├── stats.py           # 指标（请求 / 成功率 / token / 延迟分位 / 流水）
│   ├── health.py          # 通道冷却状态 + 日志环形缓冲
│   ├── fingerprint.py     # 稳定设备指纹持久化
│   ├── sse.py             # SSE 编解码（含跨包尾巴保留）
│   ├── response.py        # OpenAI 响应构建
│   └── models.py          # 请求模型
├── providers/
│   ├── doubao_web.py      # 豆包网页版逆向通道（核心）
│   ├── doubao_ark.py      # 豆包火山方舟官方通道
│   ├── deepseek_web.py    # DeepSeek 网页版逆向 + 官方 API 兜底
│   ├── qwen_api.py        # 通义千问百炼官方通道
│   ├── qwen_web.py        # 通义千问网页版逆向通道
│   ├── openai_compat.py   # 通用 OpenAI 兼容通道
│   └── registry.py        # 通道注册表
└── tests/                 # 单元 + 端到端测试（83 项）
```