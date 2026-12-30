<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/logo-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="assets/logo-light.svg" />
    <img alt="Neon2API Logo" src="assets/logo-dark.svg" width="88" height="88" />
  </picture>
</p>

<h1 align="center">Neon2API</h1>

<p align="center">
  <strong>现代多渠道 AI 模型聚合与统一调度网关</strong><br/>
  将 Miora 多账号模型池与十余路主流 AI 渠道汇聚为标准 OpenAI / Responses / Anthropic / Gemini 兼容 API
</p>

<p align="center">
  <a href="https://github.com/a06342637/2apis/actions/workflows/ci.yml"><img src="https://github.com/a06342637/2apis/actions/workflows/ci.yml/badge.svg" alt="CI" /></a>
  <a href="https://github.com/a06342637/2apis/releases"><img src="https://img.shields.io/github/v/release/a06342637/2apis" alt="Release" /></a>
  <a href="LICENSE"><img src="https://img.shields.io/github/license/a06342637/2apis" alt="License: MIT" /></a>
  <a href="https://github.com/a06342637/2apis/pkgs/container/2apis"><img src="https://img.shields.io/badge/image-ghcr.io%2Fa06342637%2F2apis-blue" alt="GHCR Image" /></a>
</p>

---

## 项目简介

**Neon2API** 是一款面向个人与团队自托管的新一代 AI 模型聚合网关。它把 **Miora**、**CodeBuddy**（国内 / 国际）、**TRAE SOLO**、**CodeArts**、**Qoder**、**OpenCode Zen**、**Kilo**、**OfficeAce**、**小浣熊**、**灵犀** 以及自定义 **OpenAI 兼容上游** 统一接入单一出口，提供智能选号、账号分组隔离、API 密钥精细治理、额度探测与全链路实时可视化控制台。

---

## 核心特性

- **全协议标准出口**
  - OpenAI Chat Completions：`/v1/chat/completions`（流式 / 非流式、多模态图片、工具调用）
  - OpenAI Responses：`/v1/responses`（原生适配 Codex CLI）
  - Anthropic Messages：`/v1/messages`（原生适配 Claude Code）
  - Gemini 原生协议：`/v1beta/models/{model}:generateContent` 与 `:streamGenerateContent`
  - 模型目录与余额：`/v1/models`、`/v1/user/balance`
- **Miora 多账号模型池与工具桥接**
  - 每账号自动隔离云端运行时与对话上下文，支持内联 base64 图片多模态、文生图 / 文生视频媒体工具及复杂多轮客户端函数调用。
  - 零积分自动探测暂停与同组无感换号、休眠运行时自动唤醒、异常连接自动清理与防泄漏。账号目录预检有等待上限，可以保留同批已验证的账号目录，不借用绑定范围外的账号或放宽 ACP 校验。
  - 客户端工具经统一 JSON 提案交接；原生云端工具事件不会被转发为客户端调用。发往 Miora 的历史对话中已声明工具名会统一隔离为 `caller__*`，并可在「网关配置 → Miora 账号」通过 `MIORA_TOOL_BLOCK_RETRIES`（默认 1，旧值 2／3 的有效预算封顶为 1）控制未出帧前的格式纠正；明确 native 工具或审批拒绝不重放。格式、合法空回答与 unknown-caller 恢复共享最多一次额外推理，保持 fail-closed，不借其他渠道额度。网关确认拒绝同一工具后，其失败回执里的空输出占位不会中断交接，仍须收到并校验新的客户端函数提案。发现自动审批模式时，选模后先切回询问模式。请求明细区分云端工具拦截、无效工具提案、上游未正常结束与空回答；仅有思考或用量的回合不计成功。客户端在等待响应头时断开，网关会清理在途请求并释放名额。上游目录会话失效时，下轮重新校验和加载，不重放推理。
  - 凭证导入同时兼容旧格式（仅 `access_token`，15 天内可正常调用、网页跨天重登提示不影响有效票）与新格式（`credential` 内带 `refresh_token`，支持后台自动续签与手动续签）；可在「网关配置 → Miora 账号」独立调整自动续签开关与提前续签窗口，凭证三点菜单支持全可续签渠道一键「手动续签」，批量导入可选勾选「更新已有账号凭证」批量补齐 `refresh_token`。
  - Miora 绑定分组查询 `/v1/models` 按订阅档位与账号白名单分桶交错快返，避免大组冷启动排队超时。
- **智能调度与账号分组隔离**
  - 支持统一扁平模型名自动调度，也支持 `模型@渠道` 定向指定；按健康度、在途并发、将过期额度与自定义权重综合选号，故障自动轮换、多轮会话自动保持粘性。未强制绑定 Miora 且携带客户端 `tools`（`tool_choice != "none"`）的多渠道请求，会优先路由到同模型的原生 `tools` 渠道。
  - 账号分组支持将 API Key 严格锁定在指定分组内（分组优先于自动渠道），互不越界。一个账号只可选择一个同渠道分组，也可以保持未分组。旧多组归属不会在升级时改动，请在「调整分组」中明确选择。
  - Miora 绑定请求通过账号目录验证出本次可用的文本候选后，可不等待其余慢目录。ACP 已确认精确匹配的聊天模型时不等待媒体目录，显式查询模型列表仍收集完整目录。客户端在预检时断开则取消预检，不发起推理。访问日志分开记录入口资源准入和 Miora 目录预检耗时。
- **企业级 API Key 与权限治理**
  - 三角色体系（`admin` / `operator` / `viewer`）、一次性激活链接、CSRF 与登录限流保护。
  - 每个 API Key 独立配置绑定分组/账号、IP 白名单、模型白名单、到期时间、多维配额（日请求/Token/成本、RPM/TPM、并发）；支持密码复核查看明文与**原地重置生成最新 Key**（保留全部策略与历史统计）。
- **可观测性与运维自动化**
  - 凭证行的三点菜单支持「停止签到／恢复签到」。停止后定时和手动签到都会跳过这个账号，保留签到历史，不影响模型调用、额度探测和令牌刷新。
  - 脱敏实时请求明细（SSE 推送）、按用户 / 渠道 / 模型 / 凭证多维成本统计与月度账单导出。推理入口触发资源预算拒绝时，访问日志附带固定错误码，便于区分排队超时和队列已满。
  - 内置后台额度探测、Token 预刷新、定时数据库备份（支持 S3 / SFTP 远程备份）、飞书 / Slack / Webhook 告警、Prometheus `/metrics` 指标及管理台在线更新。所有自动运维告警在同一事件持续期间仅新增一条站内通知并首次外发，跨静默窗、跨日和服务重启不重复提醒；恢复只更新原记录，不另发恢复通知，真正恢复后再发生可重新提醒。签到失败额外保留北京时间每天每账号最多一次的限制。Token 到期预警默认提前 1 小时，新到期时间视为新事件，不以签到成功代替续签判断；已有运行时/环境配置不会被新默认覆盖，需在管理台核查预警窗口。外发失败留存在原记录中，不对持续事件重复推送；不影响用户操作反馈和实时请求明细。运维告警默认每页 10 条，支持跨所有分页「一键全部已读」；已读独立于恢复，不解除故障或影响去重，侧栏角标显示未读数。支持经二次确认删除全部分页的通知；删除仅清空可见通知，不解除故障或丢失持续事件去重状态，重启后不会重新刷屏。版本历史补齐实际发布版本，v0.1.57 的本地改动合并纳入 v0.1.58 发布。

---

## 界面预览

| 凭证管理 · 多渠道池与分组 | 用量统计 · 实时明细与成本 |
|---|---|
| ![凭证管理](assets/screenshots/credentials.webp) | ![用量统计](assets/screenshots/stats.webp) |
| **Playground · 模型调试与对比** | **模型列表 · 能力评分与价格** |
| ![Playground](assets/screenshots/playground.webp) | ![模型列表](assets/screenshots/models.webp) |
| **上游状态 · 健康度与熔断诊断** | **API Key · 分组绑定、配额与重置** |
| ![上游状态](assets/screenshots/upstream.webp) | ![API Key](assets/screenshots/apikeys.webp) |
| **用户管理 · 角色与权限控制** | **审计日志 · 全链路操作留痕** |
| ![用户管理](assets/screenshots/users.webp) | ![审计日志](assets/screenshots/audit.webp) |

---

## 快速开始

### 方式一：Docker Compose（推荐）

支持 Linux AMD64 / ARM64。镜像示例跟随当前源码版本（`docker pull ghcr.io/a06342637/2apis:v0.1.91`），仅在对应镜像发布后可拉取；尚未发布的源码请使用下文的本地构建方式。

```bash
cat > .env <<'EOF'
APP_SECRET=请替换为至少32位随机密钥
PUBLIC_BASE_URL=http://127.0.0.1:8000
EOF

docker compose pull
docker compose up -d
docker compose exec coding2api python scripts/create_user.py admin --role admin
```

浏览器访问 `http://127.0.0.1:8000` 登录管理台，按首次使用向导导入账号凭证并创建 API Key 即可开始调用。

> 未发布的本地源码可用 `docker compose up -d --build`，替代拉取镜像与启动两条命令。公网 HTTPS 部署可使用仓库内置的 `docker-compose.public.yml`（Caddy 自动申请 TLS 证书）。

### 方式二：源码本地运行（Linux / macOS）

环境要求：Python 3.12+、[uv](https://docs.astral.sh/uv/)、Node.js 24+、pnpm 10+。

```bash
uv sync
uv run python scripts/create_user.py admin --role admin
cd web && pnpm install && pnpm build && cd ..
APP_SECRET="请替换为至少32位随机密钥" uv run python -m src.main
```

---

## 客户端接入示例

### OpenAI 兼容客户端（ChatGPT Next Web / LobeChat / Cursor 等）

- **Base URL**：`http://你的域名或IP:8000/v1`
- **API Key**：管理台「API Key」页创建的 `sk-...` 密钥

```bash
curl http://127.0.0.1:8000/v1/chat/completions \
  -H "Authorization: Bearer sk-你的APIKey" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "deepseek-v4.1-flash",
    "messages": [{"role": "user", "content": "Hello Neon2API!"}]
  }'
```

### Claude Code（Anthropic 协议）

```bash
export ANTHROPIC_BASE_URL="http://127.0.0.1:8000"
export ANTHROPIC_AUTH_TOKEN="sk-你的APIKey"
claude
```

### Codex CLI（Responses 协议）

```bash
export NEON2API_KEY="sk-你的APIKey"
codex -c "model_providers.neon2api={ name='neon2api', base_url='http://127.0.0.1:8000/v1', wire_api='responses', env_key='NEON2API_KEY' }" \
  -c model_provider=neon2api -c model='deepseek-v4.1-flash' '你的任务'
```

---

## 常用环境变量

大多数调度、限流、备份与告警参数均可在管理台 **「任务与配置」** 页面热更新；以下为常用启动期环境变量（完整配置见 `.env.example`）：

| 变量 | 说明 |
|---|---|
| `APP_SECRET` | **必填**，凭证加密与会话签名主密钥 |
| `PUBLIC_BASE_URL` | 对外访问根地址（用于激活链接、OAuth 回调与媒体 URL） |
| `HOST` / `PORT` | 监听地址与端口（默认 `127.0.0.1:8000`，容器内 `0.0.0.0:8000`） |
| `DATA_DIR` | SQLite 数据与备份目录（默认 `data`） |
| `PROVIDER_PROXIES` | 按渠道指定出站代理（如 `miora=http://127.0.0.1:7890`） |
| `CREDENTIAL_PROXY_POOL` | 全局出口代理池（分号分隔，按凭证稳定分配出口 IP） |
| `ALLOWED_HOSTS` | 允许访问的 Host 白名单 |
| `TRUST_PROXY_HEADERS` | 置于反代后启用，信任 `X-Forwarded-For` / `X-Forwarded-Proto` |

v0.1.88 的超时归因修正会保留上游尝试的真实错误及凭证。已执行的上游请求耗尽账号准入期限后，不再用后续的账号排队超时覆盖原始失败。实际未获得执行名额的超时仍记录为 `account_queue_timeout`。

v0.1.88 允许 Miora 在工具选择为 auto 或 none 时，将数字、布尔值、null 和 JSON 字符串形式的普通答复按原文返回，不再误报工具响应格式错误。JSON 对象和数组仍需符合既有工具信封规则；required、指定函数、参数 schema、原生权限和明确拒绝处理保持原有约束。

### Miora 请求对照（可选）

仅在诊断期间将环境变量 `MIORA_DIAGNOSTIC_KEY_ID` 设为目标 API Key 的数据库 ID，勿填写密钥。同时设置 `MIORA_DIAGNOSTIC_UNTIL_EPOCH` 为未来 24 小时内的 Unix 秒数，重启生效，到期自动停止采集。默认关闭，缺少截止时间或使用通配符均不启用。仅目标 Key 在明确拒绝后最多额外观察 250 毫秒，记录同一请求的 RPC 结果分类和 GET/POST 来源，不重放请求。使用专绑 Miora 的 Key 调用 `/v1/chat/completions`，按响应头 `X-Request-ID` 在服务端日志查找 `Miora comparison`。

- `ingress` 记录解析成功的入站请求体字节数，`acp_text` 记录该 Key 向 Miora 提交的文本块 UTF-8 总字节数，后者不含图片和 RPC 封装。两者口径不同。
- `legacy / completion / camel` 分别对应 `max_tokens / max_completion_tokens / maxTokens`。非空的 completion 优先，为空时使用 legacy。camel 不参与预算。ACP 以文本提示表达输出预算，无法保证硬截断。
- `repeated_users` 统计与前一条完全一致的相邻用户消息，`history` 仅列最近八条含推理字段的助手消息的零起始位置、类型及字符串字符数和字节数。不写入消息正文、工具定义或指纹。

使用 Docker Compose 时，在服务的 environment 中显式传入上述两个变量。仅在宿主机 .env 中填写不会自动传入容器。

Miora ACP 临时诊断（日志搜索 `miora.acp`）沿用现有按单 Key 开关与请求上下文校验。阶段名表示即将执行该步骤；stack_exit 表示栈退出时运行到了该回调，不表示资源关闭成功。响应及通知仅记录固定分类、布尔存在标记，以及有符号 32 位整数错误码。只从元数据提取允许列表内的原因分类，不输出原文、未知字段名、标识符或凭据。absent 表示字段缺失，other 表示值不在白名单或格式不支持。排查结束后移除开关并重启。管理员及具备服务日志读取权限的人员可以查看这些记录，关闭开关不会删除已有日志。诊断沿用服务日志的保留和轮转设置。

---

## 架构与文档

- 架构与模块设计：[`PROPOSAL.md`](PROPOSAL.md)
- 协议细节说明：[`TECHNICAL.md`](TECHNICAL.md)
- 系统架构图集：[`diagrams/`](diagrams/)

## 许可证

本项目采用 [MIT License](LICENSE) 开源许可。


Miora 沙箱准备阶段若明确返回 `FailedOperation.RequestInProgress` 且说明 sandbox lifecycle/instance update 正在进行，网关仅对运行时/会话 REST 准备操作最多退避重试两次（0.5 秒、1 秒）。仍冲突时按上游软错换号，保留已有 runtime 引用，不将暂时忙碌误作运行时失效；不重放 ACP 已提交的推理或已输出内容。该处理不消除上游拒答或沙箱故障本身。绑定账号目录错误日志使用统一脱敏摘要，疑似凭证内容仅保留异常类型。

### 流式未出帧总预算（v0.1.66）

流式执行器在首个实际响应帧之前，复用 `UPSTREAM_COMPLETE_TIMEOUT_SECONDS` 建立跨换号、渠道内部重试和模型回退的总等待截止时间（默认 600 秒，非正值关闭）。单轮首事件窗口仍独立生效；首帧之后解除该总预算，长流继续使用空闲超时。该预算从执行器开始，不包含 API 入口资源准入及前置目录阶段；非流式聚合仍保持原有单轮超时语义。默认 600 秒不会自动缩短此前 246–471 秒的请求，但可防止换号链无限延长。失败统计保留已经记录的首字指标，没有首字时仍为未知，不据此推断可安全重放。

### 小浣熊三端新人积分、F12 提取、自动命名与双轨续签（v0.1.68）

- **导入自动领分 + 行内三端单独领取**：首次导入小浣熊账号后自动领取桌面端（+3000）与移动端（+3000）新人积分（注册礼包 3000 由上游自动发放，均幂等）；凭证列表行内 `…` 菜单新增「新人三端积分」二级/三级菜单与分端状态弹窗，支持查看三端状态、单端补领或一键全领。
- **F12 一键提取 + 自动命名双保险**：单条添加、JSON 导入、批量导入与重新提取 Key 选中小浣熊时均提供 F12 Console 一键复制命令；无论通过 F12 脚本、Cookie 还是 `Copy as cURL` 导入，未手填昵称时均自动按「手机号优先、兜底 UID」命名。
- **独立「小浣熊账号」配置分组与 30 天续签闭环**：在「任务与配置 → 网关配置」独立新增「小浣熊账号」分组，集中管理自动领分、自动续签开关、提前续签窗口（默认 72 小时）、外部续签服务地址/令牌以及并发与节流参数；纯 Token 账号可在「重新提取 Key」一键复制桌面授权链接到无痕窗口完成授权并粘贴 `authorization_code`（或 `office-raccoon://` 回调串）换出全新 30 天凭证。

### API Key 多选渠道白名单与 Key 级模型别名（v0.1.69）

- **API Key 渠道绑定升级为多选白名单**：`provider_binding` 支持逗号分隔多选渠道（空串 = 自动/全部渠道），保留已选顺序并去重，同时全链路兼容既有账号绑定（`credential_ids`）、正式分组绑定（`group_ids`）、`/v1/models`、`/v1/user/balance`、`/v1/tools/*`、Miora 预检与文生图/视频媒体服务。
- **新增 Key 级模型别名（`api_keys.model_aliases`，Schema 51 → 52）**：语法与全局 `MODEL_ALIASES` 一致（`对外名=模型@渠道;…`），保存时严格校验段语法与目标模型存在性；请求入口按鉴权快照改写，优先级高于全局别名且不绕过模型白名单与渠道白名单。

### v0.1.89 Miora 免审内置工具防护与旧思考精简

- Prompt 显式封禁 Miora 免审内置云端工具（`ToolSearch`、`DeferExecuteTool`、`Fetch`/`WebFetch`、`WebSearch`、`Agent`/`Task`、`Skill`、`TodoWrite` 及云端 MCP），并在携带客户端工具编码 ACP `Conversation JSON` 时仅剥离早于最后一条 `user` 的旧轮次 `assistant.reasoning_content`（无工具纯对话保持原样，保留当轮思考、全部客户端工具定义与历史记录）。
- 诊断新增 `fetch` 类型、白名单内置工具标签（`tool=<label>`）与 `invalid_native_start` 子因（`repeat_pending` / `max_attempts`）；仅同回合容忍零数据泄漏的 `ToolSearch`、`DeferExecuteTool` 失败回执及 `WebFetch` 安全中心策略拦截，回合结束仍强制校验合法客户端 JSON 提案。
- 公网 `Fetch`/`Agent`/`WebSearch`、`DeferExecuteTool` 完成输出与 `execute`/`edit` 继续严格拦截；未出可见帧、无权限回调且本轮无 `execute`/`edit` 接触时，仅针对已知非写内置工具拦截或 `invalid_native_start`/`missing_client_proposal` 共享 `cap=1` 预算静默纠偏重试 1 次（未知 `kind=other` 输出不重放）。

### v0.1.88 Miora 普通答复兼容与超时归因修复

- 修复工具可选时普通 JSON 标量答复被误判为工具格式错误，保留原始文本，避免额外纠正请求。
- 上游请求耗尽账号准入期限后，保留真实失败类型与凭证，不让后续排队错误覆盖归因。
- 保留必选函数、参数 schema、原生权限及明确拒绝保护。Miora 网关 HTTP 500 的具体服务端原因仍待确认。

### v0.1.87 Miora ACP 来源识别与限时诊断

- 区分 GET 和 POST 通道。收到明确拒绝后，仅为开启诊断的请求额外观察最多 250 毫秒，记录同一 RPC 的迟到结果或超时，不重放请求。
- 诊断默认关闭。启用时必须同时指定单个 Key 的数据库 ID 和 24 小时内的截止时间。已有配置缺少截止时间时将停止采集。
- 本次修正了日志来源和遗漏后续错误的问题。上游首次拒绝的具体原因仍待确认。

### v0.1.86 Miora 可空输出预算回退与 ACP 脱敏诊断

- Miora 的 OpenAI 兼容输出预算优先使用非空的 `max_completion_tokens`，否则回退 `max_tokens`。两者均为空或缺失时不生成预算提示；显式零值仍拒绝，保留客户端消息次数与顺序，预算提示不保证硬截断。
- 默认关闭的单 Key 请求结构与 ACP 阶段、终态诊断通过 `MIORA_DIAGNOSTIC_KEY_ID` 启用，具体配置见上文「Miora 请求对照（可选）」。仅记录脱敏结构、固定分类、存在标记及有界整数错误码，不记录消息正文、工具定义、标识符、凭据或元数据内容。
- 明确 refusal 仍终止本轮、不自动重放；ACP 诊断不改变拒绝、异常、取消、正常响应或重试行为，不代表首次上游拒绝已经解决。

### v0.1.85 小浣熊账号临时隔离与出口诊断

- 小浣熊聊天 HTTP 403 或 SSE 错误帧中明确的 200114 仍终止当前请求，不跨账号重放。账号按 5、10、20、30 分钟递增隔离，较长的有效 Retry-After 仍生效。隔离期间的迟到响应不重复升级，原有长冷却不缩短。到期后用下一次正常请求验证，成功后清零。手动停用账号不会自动启用。
- 凭证面板从本版开始记录最近成功对话、最近出口拦截和 200114 轮次。连续 3 轮提示检查权限。带 x-tt-system-error 的边缘拦截单列 upstream_edge_blocked，不累计账号失败。普通 429 支持 resetAt / reset_at 秒或毫秒时间戳，沿用上游提示和本地退避下限。保留 200108、200109 策略。
- SQLite v54 增加三列。升级前备份，回退旧版时需同步恢复升级前的数据库。默认并发 2、启动间隔 5 秒、每分钟 6 次保持不变。

### v0.1.84 小浣熊排队与 Miora 流式拒绝处理

- 小浣熊默认单账号并发 2，启动间隔至少 5 秒，滚动 60 秒最多启动 6 次。已有环境变量和面板覆盖值优先。小浣熊专属账号队列和直接调用各自等待上限为 30 秒，已有更短的准入超时仍生效。排队超时不触发上游账号冷却。
- Miora 专属流式请求在首帧前最多保留 30 秒响应头判断时间，避免默认 5 秒宽限或 15 秒心跳提前提交 HTTP 200。明确拒绝在此期间返回 HTTP 400 和 upstream_refusal，出帧后仍按流内错误处理。代理和客户端读取超时需大于 30 秒。保留首字与速度统计，不重试明确拒绝。
- 上述调整不保证消除上游 200109 或 refusal。上线后分别观察受限比例、排队超时、首字延迟及拒绝比例。

### v0.1.83：Miora 嵌套工具参数对象兼容

- **修复合法等价提案被误拒绝**：文本工具桥接的 `function.arguments` 现在可为 JSON 对象或 JSON 字符串，和原有平铺对象统一走声明函数、参数 schema、tool choice 与并行限制；出站参数仍序列化为 JSON 字符串，相关 ID / index 仍由网关生成。
- **不放宽权限或未知结构**：数组、null、标量、未声明函数、额外信封字段、缺失必填参数或类型不符仍拒绝。原生 ACP 工具事件不进入此解码路径，原生输出与审批拒绝仍严格拦截，refusal 不重放，不减少工具集或降低 effort。
- **验收范围**：增加三种参数表示等价、非法类型与 schema、choice / parallel、真实 MioraClient 53 工具首轮交接及 native / refusal 边界回归。修复的是已证实的格式兼容缺口，不承诺所有上游 refusal 或 53 工具请求已恢复。

### v0.1.82：小浣熊限流保护、冷却合并与 Miora 有界恢复

- **冷却不被迟到错误缩短**：账号与模型冷却在同一事务中合并最大截止；活跃真实限制的来源与退避计数不会被 SOFT／OTHER 或晚到成功清弱。同轮迟到的并发限流不重复升级，只有到期后的新命中才进入下一轮。
- **小浣熊严格启动节流**：保留真实 UID 的唯一准入、直接 SSE 与连接池；同 UID 已有在途也遵守最小启动间隔，复用滑动窗口。新增 `RACCOON_REQUEST_WINDOW_SECONDS`（默认 0，关闭）和 `RACCOON_MAX_REQUESTS_PER_WINDOW`（默认 6）。生产恢复观察期建议每 UID 并发 1、间隔 3 秒、60 秒最多 6 次启动；这是本地保守策略，不是官方保证额度，不自动清真实冷却。
- **Miora 已知准备失败隔离**：仅精确的 pre-prompt `update-effort / 10005 / taskCreated=false` 在原一次重新校验仍失败后，本地隔离 5 分钟；命中不再访问 REST／ACP、不续长期限。到期按原身份锁重试准备，成功才解除。不会删除云端 runtime、借用目录 session 或降低 effort。
- **工具错误不再多轮放大**：明确 native 工具／审批拒绝不通过新 session 重放；客户端工具格式错误、合法空响应与 unknown-caller 恢复共享最多一次额外推理。保留同一回合拒绝原生执行后返回已验证 caller 提案的正常路径，旧重试值 2／3 的实际预算也封顶为 1。
- **准确诊断与性能边界**：新增有界、零内容的请求结构／准备阶段／终态和流到达时间诊断，区分首事件、首正文及有效 usage；不记录提示词、回答、工具参数或 ACP 链接。现有 `ttfb_ms` 与速度字段保持兼容，缺数据不冒称正文 token/s。
- **保留并明确未解决项**：代理、签到、三端积分、导入、续签、四协议、Key／分组边界和统计告警均保留。明确访问拒绝与 refusal 仍原样终止；减少重复失败不等于恢复官方权限，也不承诺 CC-Miora 的主拒绝原因已全部解决。

### v0.1.81：Miora 准备修复与小浣熊原版调用核心保留

- **Miora 配置一致性**：同真实身份／runtime 的自动项目与显式项目别名不会沿用彼此已失效的 tier／effort 确认；tier 更新后重新确认请求 effort，休眠或重取同 ID 时也重新应用必要配置。保持身份锁及 Key／分组授权边界，不静默降档。
- **先配置后建本轮会话**：runtime、tier、effort 均成功后再创建隔离推理 session，减少准备失败产生的无用会话；明确的 pre-prompt effort 失败按真实外层 502／内部 400 结构纳入现有最多一次重新校验，不扩大普通 409／10106、未知失败或已提交推理的重试。清本地引用不等于云端换新，持续上游故障仍会准确失败。
- **工具初次与纠正使用同一契约**：真实 caller 别名、forced、auto／required／none 与并行限制保持一致；不凭模板发明参数，不放宽函数白名单、schema、审批、拒绝 ACK 或云端工具隔离。明确 refusal 仍终止，不借换号或重放规避拒绝。
- **小浣熊保留原版直接 SSE 数据面**：参考 RobbsLuo/Coding2API v0.18.0 的固定提交，保留稳定设备头、模型回显、连接池与真实 UID 一次准入；不把签到、登录、绑定或续签加进每次聊天。代理、签到、三端新人积分、导入、桌面换码与双轨续签等新增功能完整保留。
- **减少附加等待**：绑定账号聊天的小浣熊冷目录最多 4 个工作协程，并共享 4 个真实目录 HTTP 槽；复用凭证版本缓存与编辑锁去重，收齐合法池，不改其他渠道／完整目录语义。SSH getter 只读路由快照，慢重连在受管理的后台／连接线程；完整相同配置保存不重启隧道，显式 SSH 不可用不静默直连。不同配置切换的旧流仍可能中断，本版本不承诺无损排空。
- **验收边界**：不改生产并发／真实冷却，不宣称所有 refusal／云端 session 冲突已经消失，不用保活或总体并发吞吐冒充单流 token/s 提升。真实模型表现、对应提交 CI、镜像发布和实际部署分别验收。

### v0.1.80：筛选全选后批量调整账号分组

在凭证页按渠道／搜索／状态等筛选后全选，可从批量工具栏「调整分组」把当前可见已选账号移到一个同渠道分组或未分组。不会改未选账号，也不覆盖目标组已有成员；混合渠道请先按渠道筛选。超过 200 个账号仍逐项有界执行，部分失败会保留失败项与说明，重试不重复成功项。账号／会话变化不会扩大原选择范围。

### v0.1.80：渠道边界、思考档位与明确拒绝

- API Key 的渠道白名单、正式分组及指定账号范围仍严格生效；上游失败不会借用其他渠道或绑定范围外的账号。此批改动不暂停账号，不修改生产限流或冷却配置。
- Magpie 等第三方客户端显式选择的 `reasoning_effort` 保留，网关默认不再因参数被拒而静默降一档；上游不支持时明确报错。Miora 当前已验证的受理档位仍为 `low / medium / high`，`xhigh / max` 不会被偷偷映射为 `high`；其他渠道按各自契约处理。管理员主动配置的既有档位映射仍按显式配置生效，不新增默认映射。
- 小浣熊明确返回 `200114` 时报告 `upstream_access_denied`（首帧／非流式 HTTP 403），停止本请求，不换账号或渠道继续尝试；不会将该拒绝误作账号死亡或给健康账号增加冷却。真实风控／额度保护保持。
- Miora 已确认的 `stop_reason=refusal` 保留为 `upstream_refusal`（首帧／非流式 HTTP 400）；非耗尽拒答不再触发内部提醒重试、账号 SOFT 冷却或跨账号重放。已确认额度耗尽、未标记拒答的协议故障和现有工具安全校验维持各自处理。
- Miora runtime 同时需要修改 tier 与 effort 时串行提交并分别确认，避免控制面写入竞态；保留原有最多一次准备自愈，不增加推理重试。
- 选号耗尽日志区分 `attempted` 与 `skipped_by_provider`；后者不是全池冷却，也不代表实际调用过这些账号。已输出响应头后仍使用协议错误帧收尾，不重放已输出内容。

### v0.1.80：并发协调与思考档位

- Miora 与小浣熊按真实账号身份共享执行名额；同 UID 的多份凭证、不同 Key 或 Miora 项目别名不增加容量。保持 Miora 单身份 1、小浣熊单身份 2 的默认上限，不跨 Key 渠道／组／指定账号范围。
- 账号槽暂忙时本地有界等待，默认 60 秒、32 个等待请求；在「网关配置」通过 `account_admission_timeout_seconds` 与 `account_admission_max_queued_requests` 热更。队列满／超时分别显示 `account_queue_full`／`account_queue_timeout`，不计账号故障、不暂停或冷却账号。
- 就绪查询不是准入承诺；真实准入只取得一次 Pacer／必要运行时锁，失败归还部分占用。有合法空闲身份时依原粘性／pin／溢出规则分流，同 UID 别名不是空闲替代号。
- 等待不占账号执行租约或半开位，但仍受全站请求／输入内存预算保护。取消、断开、异常和续写按唯一句柄释放；活跃长流不会仅因超过 600 秒被计为空闲，逐帧取流的新 Task 不代表整条请求结束。
- Miora 仅受理 `low / medium / high`；小浣熊受理并原样转发 `low / medium / high / max`，缺省不注入思考字段，其他值明确不支持。具体模型不接受某档位时报错，不映射、不降档，也不承诺所有小浣熊模型都支持 max。
- 现有 P0 的权限／refusal 终止与工具安全规则保留；不改真实风控冷却、不暂停此前账号，也不调整 CodeArts 并发窗口。完整检查由对应提交的 GitHub Actions 验收；发布、镜像可用与服务器实际版本分别确认。

### 小浣熊新模型命名归一与窗口解析（v0.1.67）

补齐小浣熊近期新增与已有连字符版本号模型的规范命名映射（`sn-glm-5-4` → `glm-5.4`、`sn-kimi-k3-1-pro` → `kimi-k3.1-pro`、`sn-deepseek-v4-1-flash-1214` → `deepseek-v4.1-flash-1214`、`sn-sensenova-6-9-flash` → `sensenova-6.9-flash`），使 `kimi-k3.1-pro` 可与 CodeArts / Miora 同名合并、其余新品展示与对外 ID 统一使用小数点版本号；转发仍按真实目录原 ID 下发。同时解析上游目录 `params.context_window` 与 `params.max_tokens`，补齐小浣熊模型的上下文长度与最大输出元数据。


## v0.1.91 Miora CodeBuddy _meta 拒答诊断与 cloud-tool 日志一致性

- ACP 诊断严格记录 CodeBuddy/Miora `_meta` 的安全顶层与嵌套键，识别 finish reason，并在拒答时保留脱敏的 late RPC 观测。
- 云端工具拦截的 canonical 运维日志前缀为 `Miora ACP turn blocked: upstream_tool_blocked`。

## v0.1.90 Miora 零输出拒答单次恢复、白名单 _meta 诊断与紧凑 JSON 序列化

- Plan A 新增 `miora_refusal_retry_enabled`，默认关闭。启用后只对零输出、零回调的 Miora `refusal` 做一次静默恢复，优先切换另一健康 Miora 凭证，再回退同凭证新 ACP session；重试前先探测额度，拒答不触发冷却、不跨渠道回退，且受 45 秒上限约束。
- Plan B 严格使用 `_ACP_META_KEYS` 白名单记录 `_meta` 诊断，并扩展 `metaReason` 候选；不会泄露原始值或未知键。
- Plan C 为 handoff contract、caller names 与 Conversation JSON 提供无损紧凑 JSON 序列化，保持字段和值不变。
