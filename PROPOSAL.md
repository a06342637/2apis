# Neon2API 设计文档

## v0.1.91：Miora CodeBuddy _meta 拒答诊断与 cloud-tool 日志一致性

- ACP 诊断识别 CodeBuddy/Miora 的严格白名单 `_meta` 键、嵌套键和 finish reason，拒答相关观测在诊断窗口关闭时仍保持脱敏记录。
- 拒答回合统一记录 `late_rpc_reply`，云端工具拦截运维日志 canonical prefix 为 `Miora ACP turn blocked: upstream_tool_blocked`。

## v0.1.89：Miora 免审内置工具防护与旧思考精简

- **源头禁令与旧思考精简**：`miora.tools` 在指令与契约中显式禁止 Miora 免审内置云端工具（`ToolSearch`、`DeferExecuteTool`、`Fetch`/`WebFetch`、`WebSearch`、`Agent`/`Task`、`Skill`、`TodoWrite` 及云端 MCP 工具），明确 `caller__*` 不存在于 Miora 延迟工具注册表；携带客户端工具编码 ACP `Conversation JSON` 时仅剥离早于最后一条 `user` 消息的旧轮次 `assistant.reasoning_content`（无工具纯对话保持原样，不改原 `payload`，当轮思考及全部客户端工具定义、`content`/`tool_calls`/`tool` 历史 100% 保留）。
- **脱敏诊断与零泄漏同回合恢复**：`miora.client` 新增 `fetch` 类型与白名单内置工具标签（`tool=<label>`），`invalid_native_start` 区分 `subreason=repeat_pending`/`max_attempts`；仅放行零数据泄漏、零外部副作用的 `ToolSearch` 元数据查询、`DeferExecuteTool` 失败回执及 `WebFetch` 安全中心策略拦截，回合结束仍强制校验合法客户端 JSON 提案。
- **有界静默纠偏重试**：公网 `Fetch`/`Agent`/`WebSearch`、`DeferExecuteTool` 完成输出与 `execute`/`edit` 继续 fail-closed 拦截；未出可见帧、无权限回调且本轮无 `execute`/`edit` 接触时，仅针对已知非写内置工具（`fetch`/`search`/`agent`/`web_search`/`tool_search`/`defer_execute`/`skill`）或 `invalid_native_start`/`missing_client_proposal` 共享 `cap=1` 预算静默新开隔离会话纠偏重试 1 次（未知 `kind=other` 输出不重放）。

## v0.1.88 Miora 普通答复兼容与超时归因修复

修正超时归因。上游尝试耗尽绝对账号准入预算后，使用该次上游失败的类型和凭证记账并结束，不再进入已经过期的账号排队窗口。零等待配置仍允许立即获取名额，预算内仍执行原有重试策略。此次修改不改变上游推理超时阈值，不推断 Miora 无输出的内部原因。

修正 Miora 普通答复的解析。工具选择为 auto 或 none 时，成功解析为 JSON 标量的上游文本仍是普通内容，保留原文，不生成工具调用、不触发格式纠正。JSON 对象、数组及实际函数提案仍走既有信封和参数校验；必选工具与原生拒绝后的处理不放宽。本次仅定位工具响应误判，与模型网关 HTTP 500 的内部原因无直接结论。

## v0.1.87 Miora ACP 来源识别与限时诊断

- 区分 GET 和 POST 通道。收到明确拒绝后，仅为开启诊断的请求额外观察最多 250 毫秒，记录同一 RPC 的迟到结果或超时，不重放请求。
- 诊断默认关闭。启用时必须同时指定单个 Key 的数据库 ID 和 24 小时内的截止时间。已有配置缺少截止时间时将停止采集。
- 本次修正了日志来源和遗漏后续错误的问题。上游首次拒绝的具体原因仍待确认。

## v0.1.86：Miora 可空输出预算回退与 ACP 脱敏诊断

OpenAI 兼容接口允许可空的输出限制。Miora 的 `output_budget` 选择非空的 `max_completion_tokens`，否则读取 `max_tokens`。两者均缺失或为空时不生成预算提示。显式零值仍拒绝。保持客户端提交的消息次数和顺序，禁止根据相同文本推断重试。上游明确返回 refusal 时终止本轮，不自动重放。

通过 `MIORA_DIAGNOSTIC_KEY_ID` 选择单个已鉴权 Key，必须同时设置 24 小时内的 `MIORA_DIAGNOSTIC_UNTIL_EPOCH`。区分 GET 和 POST 终态来源，明确拒绝后仅观察同一 RPC 最多 250 毫秒，忽略内容且不重放，不改变错误分类。仅专绑 Miora 的 Chat Completions 请求记录入口结构，Miora ACP 提交阶段记录文本大小和结构，沿用原有 request_id 关联。不持久化跨轮正文或比较指纹。默认关闭，详见 README。

在已有请求或会话匹配之后旁路观测 ACP 结果及错误形状。stop 优先取 result.stopReason；error、errorCode、errorType 优先取外层响应，缺失时才查看 result。显式 null 不当作缺失。message 只记录存在性。v0.1.87 起，data 仅提取有界整数码及允许的类型，_meta 仅提取允许的原因分类。诊断不改写帧，不改变拒绝、异常、取消及正常响应的处理，不重试，也不据此推断上游原因或宣称已解决首次拒绝。

## v0.1.83：Miora 文本工具提案参数表示兼容

- 文本桥接中嵌套 `function.arguments` 允许字符串或 JSON 对象，均进入既有 `_decode_arguments`、函数白名单、choice、parallel 与 schema 校验；客户端出站仍是 JSON 字符串，网关相关 ID / index 保持自建。
- 不接受数组 / null / 标量、不放宽 root 或 nested function 字段、不填充任意参数，不改变原生 ACP 通知或权限 ACK、refusal、真实冷却与身份 / Key / 分组边界。
- 三种表示（flat-object / nested-string / nested-object）做等价性与安全负例；真实 MioraClient 2 / 53 工具离线交接应一轮成功，不因对象表示触发第二轮格式纠正。保留同回合确认拒绝后合法 caller 提案，原生执行输出不转成客户端调用。
- 无 schema / 依赖 / Docker 配置变更。对应 SHA 全量 CI、正式镜像及服务重启健康分别验收；此补丁不宣称上游 refusal 主因已解决，也不以新增接受格式规避权限或内容拒绝。

## v0.1.82：小浣熊启动节流、单调冷却与 Miora 有界恢复

- **单调冷却合并**：账号／模型 `save_error` 在原事务中读取当前状态并保留最大期限；活跃上游来源不被本地弱错误清弱，活跃 restricted 的计数不被迟到成功或短错误重置。模型活跃 concurrency 同轮迟到响应不提高 hits；只在真实到期后 240 秒命中链内升级，保留不同账号 burst 保护。没有新增 schema 或伪造官方恢复时刻。单行模型冷却合并不同原因时保留最大期限并优先保留不可被成功收尾清掉的活跃上游来源；这是保守保护，不代表官方增加了新 TTL。
- **小浣熊单次启动保护**：Pacer 新增默认关闭的 `strict_start_interval`，仅小浣熊装配启用；实际每次启动更新下一间隔，即便同 UID 已有流也受约束。legacy 与 owned lease 共用实际容量／窗口，不预占未来名额睡眠，取消不归还其他请求的名额。新增小浣熊窗口热字段，默认窗口 0／次数 6保持旧部署兼容；生产独立热配建议 1 并发／3 秒／60 秒 6 次，本地策略不代表官方限额。
- **Miora 准备隔离**：只在明确 update-effort 10005／set effort failed／taskCreated=false 的原单次 revalidation 仍失败、未提交 prompt 时开启 300 秒本地 guard。期限在有界身份／实际项目别名缓存中共享，命中不访问上游、不续期；专用异常的 local_retry_until 与真实上游 retry_at 分离，执行器保留更长冷却。普通错误／生命周期 busy／refusal／权限不误入；不删 runtime、不降 effort。
- **统一额外推理预算**：native 工具／权限拒绝不 fresh-session 重放；格式纠正与合法 empty／unknown-caller 恢复共享最多一次额外 prompt。默认重试项为 1、旧 2／3 兼容读取但执行封顶；同 ACP 回合的严格 caller 恢复保留，已出帧不重放。明确 refusal 继续终止，不为压低错误率恢复旧换号行为。
- **隐私与可观测性**：请求结构只记录受控模型／effort／工具数量／choice 枚举／角色计数与有限布尔；终态来源、回调 ACK、准备和流到达耗时单独归因。不记录 token、ACP 链接、提示词／回答、参数／schema／命令路径或 session ID。现有统计字段不偷换为正文 TTFT，无完整 usage 或可测到达窗口则速度未知。
- **验收和边界**：离线复现、对应 SHA GitHub 全量行／分支 100%、正式镜像与实际服务重启各自验收。准备隔离和重试长尾修复不能当成 CC-Miora 主 refusal 已恢复，官方权限／拒绝原因仍须真实协议证据。不清真实冷却、不自动暂停账号、不换出口规避规则；原代理／三端积分／导入续签／四协议／Key 分组配额功能保留。

## v0.1.81：Miora 运行时配置修复与小浣熊原版核心保留

- **同运行时配置确认**：在现有真实 identity 锁内，使同 runtime 的项目别名失效彼此的旧 tier／effort 确认；写入前撤销旧确认，成功才提交，tier 变化后重确认目标 effort。404／无 acpLink／必要失效入口统一处理，同 ID 重取也不能复用旧确认；不同 identity／runtime 不污染。
- **准备顺序与恢复**：runtime → tier → effort → 独立本轮 session，配置失败不创建推理会话或发 prompt。已知 pre-prompt update-effort 失败的实际 outer 502／inner 400、code 10005、taskCreated=false 结构纳入原有一次 revalidate，不引入删除 runtime、复用目录 session、任意 409／10106 或 prompt 后重试。重新校验可能取回同 runtime，日志不能称云端换新；持续故障仍失败。
- **工具桥接契约**：初次与纠正共享实际 alias、forced、auto／required／none、parallel 限制；维持严格 JSON 根信封、函数白名单／schema、拒绝 ACK、失败缓冲及原生云端工具隔离，不新增推测补参／模型 formatter。明确 refusal 不是 runtime 失效证据，终态拒绝保护与真实 CREDIT 处理不变。
- **小浣熊原版借鉴**：固定参考 RobbsLuo/Coding2API v0.18.0／ba78c0a4e32c；保留原版稳定设备头、直接 SSE、池复用与 UID pacing，并保留本项目单次 admission／精确释放。不同 UID 合法分流，同 UID 别名不虚增容量，默认单身份 2 不变；不改生产热值，不新增第三套调度器或强制模型降档。
- **绑定聊天冷目录**：内部 raccoon_parallel 仅在绑定账号聊天启用；最多 4 个请求所有的 worker 与共享 4 个真实目录 HTTP 槽。编辑锁 → 当前凭证／版本／热缓存 → cold 槽 → 再校验 → 网络 → 发布前复核；同 CID 去重，无跨请求 Task registry。收齐原授权池，删除／暂停／provider 或票据变化不能复活旧目录。取消不写负缓存／冷却，Miora 和其他渠道、force／完整目录保持原语义。
- **代理控制面**：小浣熊 resolver 仅读不可变路由快照，不抢慢网络锁或同步 connect／is_alive；慢重连由专用线程／lifespan 单所有者维护。相同完整配置保存省去重启与重复配置写入，审计保留；显式 SSH 无有效路由按已有 EgressUnavailable／NETWORK 失败，不回落直连。transport 修复优先保 listener／URL，generation／closing 约束迟到工作，shutdown 不复活；不承诺跨配置在途流无损切换。
- **保留功能及验收**：代理 HTTP／SOCKS／SSH、主机指纹和密文存储、签到／当天流水、三端新人积分、F12／批量导入、自动命名、桌面换码和外部／密码续签、四协议工具／reasoning／usage、Key／组／配额、筛选批量调组与告警审计均保留。不恢复 CAPTCHA 自动处理、不清真实限制。无 schema／依赖／Docker 配置变更；新增分支测试，对应 SHA 全量 CI、Publish 与实际服务重启健康分别确认，不用日志或模拟延迟宣称所有 Miora 故障／上游 token/s 已改善。

## v0.1.80：账号并发协调与筛选批量分组

- 统一版本源、回落版本、前端 package 与 uv 本项目锁定元数据到 0.1.80，发布历史记录源码版本；正式标签／镜像需独立发布，当前不部署服务器。
- 纳入已批准的 P0 与并发协调：真实身份单一准入、稳定 owner／唯一租约与半开、有界公平队列、准确拒绝和思考档位；Key 渠道／组／账号边界保持，不暂停账号。
- 筛选全选后批量「调整分组」只针对当前可见的已选账号，同渠道选择一组或回到未分组；复用单条 move 的 expected_group_ids 乐观并发校验，有界并发执行，不覆盖目标组的整体成员。
- 大于 200 个账号不截断，逐项报告成功／失败；成功项移出选择，失败保留且重试只处理失败项，409 需重新载入；卸载／会话改变停止未发出操作，避免旧任务借用新会话。
- GitHub Actions 执行完整后端行／分支 100%、前端、平台、Compose 与安全检查，全部通过后合并；本机只做本轮针对性验证。

## 本地并发协调：身份准入、owner 与档位集合（未部署）

- 账号名额以 provider 的真实聊天身份键为准：Miora identity（不含项目别名）、小浣熊 UID／保守缺 UID 桶。Key／正式分组／模型仅限制候选和公平机会，不进入容量键或产生新配额；默认上限保持 Miora 1／小浣熊 2。
- Provider 暴露纯本地 Readiness 与原子 try_admit，复用原 Pacer／运行时锁；不能取得全部门闸则归还部分占用。有内部 Admission 的流只消费原门闸，不再次 paced；直接调用仍走同一保护。Admission 验证实例归属、身份、lifetime 与消费状态，不接受用户输入的“已准入”标记。
- 执行器在参数验证、原授权集合与当前账号状态过滤后争取准入，实际取得后才记 attempt／执行 lease／半开；忙碌竞争不增 tried，也不冷却账号。有界公平队列默认 60 秒／32 个请求，独立于资源／输入预算；同 Key 显式会话轮流，无会话 FIFO，不竞争的合法池不被队头堵住。等待期限不因唤醒重置，取消移除本人票据。
- 等待后刷新候选只与最初授权 CID／provider／模型策略求交，保留 tried、渠道跳过及有效本地 penalty。身份缓存有界、可失效，真正准入用当前凭证核对，不以编辑版本代替冷却新鲜度。
- InflightLease 与 ProbeLease 使用唯一句柄及稳定 RequestLifetime，不用短 anext Task 存活判断整条流。活跃 owner 超过 600 秒仍在途；只清 closed／GC 孤儿。旧请求晚 release／confirm 不触碰新租约／探测，先关闭实际上游再归还本人名额，顺序续写复用原 Admission。
- 新增热字段 account_admission_timeout_seconds（0–300，默认 60）和 account_admission_max_queued_requests（0–256，默认 32）；本地队列满／超时使用安全 503 错误 account_queue_full／account_queue_timeout，各协议与统计／界面枚举同步。全站入口活跃请求和输入预算仍保留，不释放内存护栏冒充吞吐优化。
- 思考集合：Miora low／medium／high；小浣熊 None／low／medium／high／max（None 表示不指定），未知或上游不支持明确拒绝，无静默降档／默认模型能力推断。P0 权限／明确 refusal 终止规则完整保留。
- 无账号暂停、生产参数修改、依赖／schema 变更或 CodeArts 窗口调整；仅本地实现。完整 Linux 路由、全量 CI 和新服务启动／重启验证仍需受支持环境及单独发布授权。

## 本地 P0：明确拒绝、原思考档位与 runtime 准备（未部署）

- 本批修复不暂停账号，不改变 API Key 渠道／分组／指定账号边界，不增加跨渠道回退、上游重试或生产并发；下方发布记录保留历史行为，明确 refusal 的现行处理以本节为准。
- 小浣熊仅依据 HTTP 403 合法 JSON 的明确 `200114` 或 SSE 的同一结构化业务码识别访问拒绝，抛受控 `UpstreamAccessDenied`：`upstream_access_denied`、HTTP 403、脱敏公共说明。本请求立即结束，不以换账号／渠道规避权限拒绝，不禁用或冷却账号。
- `UpstreamIncompleteResponse` 增加受控 `stop_reason` 元数据。ACP 或原始 result 确认 `refusal` 时使用 `upstream_refusal`、HTTP 400，阻断同请求内部提醒重跑与非耗尽账号轮换，保持无输出失败记账；不得依据错误正文中的任意 refusal 字样猜测。已确认积分耗尽仍遵守既有 CREDIT 保护；工具回调失败、空回答与未知终态不冒充明确拒答。
- 统一首帧状态映射、非流式异常及保活正文、四协议错误帧和 stats／前端枚举；晚错误不改已提交 HTTP 头，不泄露上游正文或伪造成功。
- 显式 `reasoning_effort` 默认不自动降档，管理员既有显式映射保持。旧一次降档机制只在独立执行器装配显式 opt-in 时保留，不添加用户请求体私有参数或默认档位。
- `_prepare_turn` 在同身份锁内依次提交 tier／effort，各成功后才提交对应 applied 状态；最多一次已存在的 runtime 自愈，不让另一并发设置任务在 reset 后继续写旧实例。客户端选择的 effort 值不变。
- 请求候选快照增加真实尝试与渠道跳过集合，耗尽日志区分 `attempted`、`skipped_by_provider` 与真实账号／模型冷却；限制处理仍停止渠道扇出。restricted HTTP 日志仅补已确认的 200108／200109 业务码，不输出上游正文。
- 无 SQLite schema 变更。验证在本地模拟边界进行；生产账号、运行配置和服务未操作。

## Neon2API v0.1.69 API Key 多选渠道白名单与 Key 级模型别名

- **多选渠道白名单**：`api_keys.provider_binding` 语义由单渠道升级为逗号分隔白名单（`''` = 自动/全部渠道；去重保序，限制条数与单条长度上限）。全链路统一走 `auth.access` 的 `parse_provider_bindings` / `binding_allows` / `normalize_provider_binding`，覆盖 `admin_keys`、正式分组 `db.groups.resolve`、`/v1/models`、`/v1/user/balance`、`/v1/tools/*`、Miora 预检与媒体服务 `media.service`、以及执行器 `executor._apply_binding`；完整保留指定账号（`credential_ids`）、正式分组（`group_ids`）与明文复核查看（`key_enc`）。
- **Key 级模型别名（Schema `51 → 52`）**：`api_keys` 经幂等迁移补列 `model_aliases TEXT NOT NULL DEFAULT ''`（与全局 `MODEL_ALIASES` 同语法：`对外名=模型@渠道;…`）。管理台保存时严格校验段语法与目标模型存在性（冷启动无目录豁免）；请求进入 `/v1/chat/completions`、`/v1/responses`、`/v1/messages`（含 `count_tokens`）与 Gemini（含 `:countTokens`）时经 `apply_key_aliases` 优先改写，显式 `@渠道` 不受改写，且改写后仍受模型白名单与渠道白名单约束。

## Neon2API v0.1.60 Miora 未出帧拒单换号、重试首字超时重置与空终态自愈

- **未出帧 `stop_reason=refusal` 受控换号**：`UpstreamIncompleteResponse` 新增 `retryable_before_output` 标志。当 Miora 仅缓冲本地思考帧或未知客户端工具名、尚未向调用端输出任何可见帧（`yielded_visible=False`）且未触碰真实云端原生工具时，同号重试仍遇 `refusal` 会标记 `retryable_before_output=True`，交由 `Executor._credit_turn_failure` 直接短冷却并受控换号（不重复触发额度探测，已出帧或触碰真实云端原生工具绝不换号）。
- **内部新会话重试重置未出帧首事件超时**：经 `request_context.first_event_reset_scope` / `reset_first_event_deadline` 通知执行器在未出帧阶段刷新 `first_event` deadline，避免工具缓冲与内部新会话重试累计耗满 `STREAM_FIRST_EVENT_TIMEOUT_SECONDS`（120s）而误杀正在生成的重试轮；已出帧阶段严格不重置空闲超时，整轮仍受 `complete_timeout_seconds` 总上限约束。
- **空终态无感自愈**：`MioraEmptyResponse` 延迟释放缓冲帧至校验有有效正文或工具调用后，且在 `yielded_visible=False` 与零原生工具接触时支持最多 1 次新会话重试，不泄漏丢弃的思考帧。

## Neon2API v0.1.59 Miora 工具重试漏洞修复、错误归因修正与禁用账号直删

- **修复 `refusal` 重试绕过工具拦截自愈循环**：`MioraClient._stream_session` 将 `retry_refusal` 合并回同一 `while True` 重试循环内（单次请求仍最多触发一次 `refusal` 重试），保留 `buffer_for_retry=can_retry` 与 `MioraCloudToolBlocked` / `MioraToolResponseError` 捕获，避免先遇 `stop_reason=refusal` 后再遇云端原生工具拦截时直接逃逸报错。
- **修正非限流软错误误标为「额度耗尽」**：`executor._failure_type` 在进入 `ErrKind.SOFT -> rate_limit` 前，将有余额零进展拒单（`_ZeroProgressTurnFailure`）归类为 `upstream_incomplete_response`，将流式超时（`_StreamTimeout`）归类为对应的 `upstream_first_event_timeout` / `upstream_idle_timeout`，并将上游 5xx HTTP 软失败归类为 `upstream_error`；真实 429 限流与零余额 `_CreditExhaustedTurn` 保持 `rate_limit`。
- **凭证批量「删除禁用账号」与超 200 账号自动分片**：凭证管理页删除菜单在「无额度账号删除」下方新增「删除禁用账号」（`action="delete_disabled"`），不复查上游、原子删除 `disabled=1` 凭证并清模型冷却（保留未禁用账号、operator + CSRF + 审计）；前端批量删除与批量操作在选中超过 `200` 个账号时自动按每批 `200` 条顺序分片提交并汇总结果，解决全选大渠道后报错 `too many credentials (max 200)`。

## Neon2API v0.1.58 全部告警删除与阅读确认

- **删除全部分页通知**：`POST /api/alerts/delete-all` 在管理员权限、CSRF 与审计保护下，幂等清空所有分页的可见告警。界面提供数量、删除范围和不可撤销确认，删除成功后重置页码并刷新告警列表与未读角标。
- **删除不等于恢复**：`alert_events` 增加 `deleted_at`，经 schema 51 幂等迁移补列。列表与总数/未读数排除已删除通知，但未恢复事件继续保留内部去重状态，服务重启、持续命中与签到日限制不因删除丢失。自动恢复后内部历史可按既有保留期清理；真正恢复后的新事件仍可创建新通知。
- **合并本地改动**：纳入未独立发布的 v0.1.57 十条分页、跨分页全部已读、独立 `read_at`、未读角标及版本历史补齐，不创建虚假的 v0.1.57 Release 链接。发布前执行全部 GitHub CI 与100%覆盖率门禁。

## Neon2API v0.1.57 运维告警分页与全部已读（未独立发布，合并至 v0.1.58）

- **默认十条分页**：运维告警页面和列表 API 默认每页 `10` 条，保留下方分页与页大小选择，不改变其他列表的全局默认值。
- **全部已读独立于恢复**：`alert_events` 新增可空 `read_at`，通过幂等迁移为老库补列；`POST /api/alerts/read-all` 在管理员权限、CSRF 和审计保护下标记所有分页的未读告警，包括已恢复历史，重复调用返回更新数 `0`。列表返回每行阅读时间与全量未读数，侧栏告警角标按未读数展示。阅读确认不修改 `resolved_at`，不解除故障，也不清除未恢复事件去重状态。
- **历史补齐**：管理台版本历史按已有发布与设计记录补齐 `v0.1.43–v0.1.56` 的实际版本（不存在的 `v0.1.47` 不虚构），并标注本地待发布的 `v0.1.57`，保持原系列与版本折叠层级。
- **发布边界**：该批改动最初只更新本地源码，未独立发布；随后连同全部删除功能统一纳入 v0.1.58。

## Neon2API v0.1.56 全部运维通知按事件只提醒一次

- **统一事件去重**：凭证池、任务失败、Token 到期、错误率、Key 用量、非工作时段、预算、渠道死亡与签到失败共九类自动运维告警，统一在现有 `AlertTask` 中按 `(rule, scope)` 的未恢复生命周期仅首次落库与外发，复用数据库未恢复记录重建，跨静默窗、跨日与服务重启不重复提醒，不新增第二套通知仓储或 schema。
- **恢复与新事件**：连续未命中达到恢复迟滞后只标记原记录已恢复，不另推恢复通知；真正恢复后的新故障可再次提醒。签到失败保留北京时间每天每账号最多一次的既有限制。Token 的到期时间变化视为新事件，先结束旧记录再记录新事件；历史清理保留未恢复告警，避免长期故障丢失去重状态。
- **Token 提醒默认一小时**：`ALERT_TOKEN_EXPIRY_HOURS` 默认由 `24` 改为 `1`，任务独立构造默认同步；已有运行时或环境配置不自动覆盖，升级后需核查实际预警窗口。签到成功不等于 Token 续签，仍以实际到期时间判断。
- **覆盖范围与边界**：统一覆盖站内运维告警及通用 Webhook、飞书、Slack；外发失败在唯一告警记录中保留错误，不重复推送持续事件。用户操作成功/失败反馈、会话过期提示和实时请求流不属于自动运维事件，保持原行为。此去重不承诺网络崩溃或多进程下跨系统事务 exactly-once；本版本不重复添加已有 Miora 工具隔离/重试，不放开云端工具输出。

## Neon2API v0.1.55 Miora 历史工具名隔离与云端工具拦截无感自愈

- **历史对话工具名统一隔离**：`miora.tools.prepare_prompt` 在序列化 `Conversation JSON` 时，将历史 `assistant` 消息的 `tool_calls[].function.name` 及 `tool` 消息的 `name` 中命中已声明客户端函数表的名称统一改写成 `caller__*` 别名（不改动原始 `payload`，保留全部 `tool_call_id` 与参数），避免几十万 token 长历史里的原始工具名反复诱导模型误触 Miora 内置云端 `Terminal`。
- **缓冲思考帧与无感纠偏重试**：在「网关配置 → Miora 账号」新增热配置 `MIORA_TOOL_BLOCK_RETRIES`（默认 `2`，范围 `0–3`；裸构造 `MioraClient` 保持默认 `0`）。带启用客户端 `tools` 的请求在尚有重试配额时本地缓冲思考/用量帧，不做 `pending` 提前掐断，完整保留现有同轮自愈与客户端工具调用；仅在确实触发 `MioraCloudToolBlocked` 或 `MioraToolResponseError`（无效工具 JSON）且未向客户端吐出任何可见帧时，自动新开会话附带纠偏提示重试，仍严格维持 fail-closed 云端输出拦截，不切其他渠道也不消耗其他分组额度。

## Neon2API v0.1.54 信任 Miora 新沙箱域名 `*.agentos-app.space` 与 `/v1/models` 后台刷新

- **Miora 新官方沙箱集群兼容**：实测 Miora 已将部分新账号运行时分配至 `*.agentos-app.space`（如 `ap-johorbahru.agentos-app.space`）。`validate_acp_link` 将受信任沙箱后缀扩展为 `.sandbox.cloudstudio.club` 与 `.agentos-app.space`（均要求非裸根域名），其余 HTTPS / 443 / `/acp` / 无查询片段 / 非空短票 / `ensure_public_host` 公网 SSRF 防护保持完全不变，消除「Miora 返回了不受信任的 ACP 通路」误拦截。
- **Miora 绑定 `/v1/models` Stale-While-Revalidate**：在 `fast_listing=True` 路径下，若所有 `(subscription_signature, allowed_models)` 分桶已有版本匹配且未超过 1 小时（`ACCOUNT_MODEL_STALE_SECONDS = 3600`）的完整目录缓存，即使超过 5 分钟 TTL 也毫秒级直接返回旧目录，并在后台去重异步刷新各分桶代表账号（任务托管于 `model_refresh_tasks`，随 lifespan 回收），彻底避免第三方客户端拉取模型列表偶发卡顿或超时。

## Neon2API v0.1.53 Miora 自动续签热配置、全渠道一键手动续签与 `/v1/models` 快速目录

- **Miora 自动续签独立热配置**：在 `任务与配置 → 网关配置 → Miora 账号` 新增两项热更新配置：`MIORA_AUTO_REFRESH_ENABLED`（默认开启，关闭时仅跳过 Miora 后台预刷新，不影响手动续签与其他渠道）与 `MIORA_REFRESH_SKEW_HOURS`（默认 `0` 沿用全局 `REFRESH_SKEW_HOURS`，可单独设 `1..336` 小时提前轮转 15 天票据），实时传入 `RefreshTask` 生效。
- **全渠道三点菜单一键「手动续签」**：在凭证行三点菜单中为全部支持 `refresh` 的渠道（Miora、CodeBuddy、CodeBuddy 国际、TRAE、Qoder、CodeArts、OfficeAce、小浣熊）新增直达「手动续签」入口，直接触发 `POST /api/credentials/{id}/refresh` 并刷新状态；无 `refresh_token` 的旧版 Miora 凭证保持置灰并提示先补齐续签票。保留下方「重新提取 Key」用于替换凭证或重新授权。
- **修复 Miora 绑定分组 `GET /v1/models` 25 秒超时**：`_scoped_http_entries` 调用 `account_model_tables(..., fast_listing=True)`，按 `(subscription_signature, allowed_models)` 分桶交错排布并提前收口，覆盖每个订阅档位与账号白名单分桶后即返回（温缓存毫秒级返回、冷目录数秒返回），不再让 50 账号大组占满 `miora_catalog_slots` 拖到 25 秒触发客户端 `context deadline exceeded`。
- **Miora 提取教程与工具防误触优化**：更新「添加凭证」与「批量导入」中的 Miora 新版 JSON 提取脚本（带 `return` 显式校验，兼容网页屏蔽 `console.log` 与无痕登录提示）；`tools.py` 在 `Client handoff` 末尾显式加强禁止调用云端内置 `Terminal` / `Bash` / `Read` / `Find` / `Grep` / `Write` 约束。

## Neon2API v0.1.52 Miora 新旧凭证双兼容、批量续签补全与多渠道工具分流

- **Miora 新旧凭证兼容与防呆**：`MioraCredential` 与前端导入解析同时支持仅含 `access_token` 的旧格式（15 天有效期内正常调用、`needs_refresh` 恒为 `False`）及在 `credential` 内附带 `refresh_token` / `refreshToken` 的新格式（支持 `RefreshTask` 自动与手动轮转续签）；同时过滤 `"null"` / `"undefined"` / `"none"` 占位串，避免采集脚本序列化缺失值触发无效 401 续签并误禁用健康账号。同 `uid` 就地合并时保留既有 `project_id`。
- **批量补全与列表可见性**：`POST /api/credentials/batch-import` 新增默认关闭的可选布尔参数 `update_existing`（`False` 保持既有重复跳过契约；`True` 时对具备稳定 `uid` 的手工合并渠道就地更新不同内容的新凭证并返回 `merged` 标记）。SQLite `SCHEMA_VERSION` 升至 49，`credentials` 幂等补列 `has_refresh_token INTEGER`（老库按需从密文推导、不下发明文），管理台据此在 Miora 行显示「自动续签／仅短期票」并在无续签票时提示先替换含 `refresh_token` 的凭证。
- **方案 A 多渠道工具分流与 Miora 诊断**：经实测确认 Miora 上游 ACP 没有官方禁用云端内置工具模式（`default` / `plan` 下沙箱仍可能免审执行 `Terminal` / `Read` / `Find`）。未强制绑定 Miora 且携带启用客户端 `tools`（`tool_choice != "none"`）的多渠道请求，在存在健康的非 Miora 原生 `tools` 候选且无显式 `pinned` Miora 账号时，调度优先走原生 `tools` 渠道；显式 `@miora`、绑定 Miora 的 Key/分组及无工具请求保持原策略。Miora 的 `native_output_present` 告警补充固定白名单 `kind`（`read` / `edit` / `execute` / `search` / `other`），不记录任何命令、路径或输出内容。

## Neon2API v0.1.51 Miora 聊天目录与排队诊断

- 单渠道绑定的 Miora 聊天请求在同一账号的 ACP 目录命中明确请求的原始文本模型、且目录未声明不可用时，跳过图片／视频目录；默认选模、别名映射到其他原始 ID、未精确命中、完整目录、强制刷新及混合渠道保持原路径。聊天专用目录不可充当完整列表；不跨账号或凭证／订阅版本复用，也不调整模型白名单、工具校验、云端工具拦截或重试。
- 访问日志按原请求 ID 追加 `budget_wait_ms` 与 `miora_catalog_ms`（仅在该阶段发生时记录），用于区分入口准入、目录预检和原有统计中的推理阶段耗时。日志不附加请求体、工具参数、凭据或模型输出，不调整队列上限。

## Neon2API v0.1.50 Miora 对话稳定性与单账号签到

### Miora 对话终态与断开清理

- 同一 ACP 对话的 RPC `result` 为空对象时，只从明确成功的 `session/endTurn` 补齐结束原因；不覆盖已有终态或错误，不把仅含思考、用量或空白的回合当成功。空回答在请求明细单列 `upstream_empty_response`，保留已知用量，不因此换号或重发。
- 拒绝云端权限的本地确认先到时，有界暂存其工具 ID，仅用于同一回合中随后匹配的有效 `pending` 开始事件。仍需匹配的失败回执、成功终态及新生成且通过校验的客户端工具提案，不授权或转发原生工具，不放宽参数校验。
- 聊天兼容接口读完请求体后，在目录预检及等待响应头期间监听客户端断开，取消并等待工作清理、归还 Key／用户和推理名额；发头前结束监听，不与响应争抢 ASGI 接收。保留心跳、队列限额、原分组和模型策略。

### 单账号签到启停

- 账号行的「更多操作」可停止或恢复此凭证的签到。`PUT /api/credentials/{credential_id}/checkin-settings` 接收严格布尔值 `paused`，沿用 operator/CSRF 校验；凭证列表返回 `checkin_paused`，管理审计记录变更。旧库增量补列，默认不停止。
- 定时、手动和批量签到均尊重此开关，等待中的账号在发起签到前再检查一次；已经发出的请求不强行取消。批量结果将停止的账号单列为跳过，组头与失败告警不再计入这些账号，历史仍可查看。恢复后遵循原签到时点、退避和去重，不立即发起请求。开关只作用于该凭证，不改模型调度、探测、刷新或其它账号。

### Miora 空拒绝回执兼容

- 只有本轮网关已确认拒绝的同一原生工具，其 `status=failed` 的 `tool_call_update` 中的 `rawOutput={}` 才是空回执。通知仍须为空或属于现有拒绝通知白名单；单凭上游的文本提示不能获得该兼容处理。本轮正常结束且有新的、通过白名单及参数校验的客户端函数提案才可继续交接。不授权云端执行、不转发原生工具事件，不新增重试、换号或回退。
- `native_output_present` 的日志在原有错误分类后追加阶段、受控状态、两类输出字段的形状和当前工具的直接拒绝确认标志。不记录原生工具 ID、标题、路径、参数、输出或上游任意状态文本。

## Neon2API v0.1.49 Miora 分组预检与对话失败处理

- 绑定 Miora 的推理请求优先使用同组、同凭证与同订阅版本仍有效的模型目录。若需刷新，确认有可立即调度的目标文本模型后，可短暂收集其他就绪结果，再取消尚未完成的拉取。保留手动 pin、会话亲和和全部路由过滤；不借用组外目录，显式目录读取与其他渠道的行为不变。
- Miora 目录预检期间监听客户端断开，取消并等待目录任务清理，避免已断开的探测继续占用生成名额。保留队列并发、输入预算和超时上限。
- 若上游披露自动审批模式，在选模之后切回询问模式。如明确回报仍在自动审批则不发送推理。原生工具防护、客户端函数校验及 ACP 通路校验不变。上游未正常结束单列 `upstream_incomplete_response`，不把拒绝原因猜成额度或 Key 问题。

## Neon2API v0.1.48 Miora 工具交接、目录恢复和错误归因

- 客户端函数在 ACP 提示的工具目录、强制选择与末尾列表统一使用 `caller__` 名称；只有一种 JSON 提案格式。原始对话历史保留名称与参数原样，解析器仍验函数白名单、参数 schema 和 `tool_choice`。
- 统计明细保留两类受控错误码 `upstream_tool_blocked` / `upstream_invalid_tool_response`，不再与通用 `upstream_protocol` 混淆。真实云端工具输出仍拒收，不因这类错误换号、自动重放或冷却凭证。不改旧用量记录、ACP 通路信任规则或 HTTP 保活语义。
- Miora 的目录 RPC 即便成功，只要目录快照无法解析，就丢弃无效的目录会话与运行时引用；下一轮刷新通过原有流程建立新会话。保留最后一次有效模型表，不把无效回包当成功，不额外发送推理。
- 推理入口的资源预算拒绝通过内部请求作用域传递固定 `error_code`，访问日志可区分排队超时、队列已满与单请求输入预算超限；不读取响应体，不改变限额、排队或重试策略。

## Neon2API v0.1.46 账号分组单选、签到降噪与 Miora 稳定性

- 账号最多新加入一个同渠道分组。`PUT /api/credentials/{credential_id}/group` 提交目标 `group_id`（`null` 为未分组）及原归属 `expected_group_ids`；旧归属已变返回 409。移动和各受影响分组的版本递增在一个事务内，不改 Key 的绑定关系，不在升级时自动移动旧多组成员。
- Miora 账号目录把编辑锁、共享槽位和拉取纳入同一预算。超时未完成的账号不写负缓存、也不参加本次选号；同批已通过校验的账号目录仍可用。不扩大账号范围，不改变 ACP 地址校验和工具防护。
- ACP 会话持有 GET、RPC 和控制池的租约，直到本地流和远端连接完成清理。连接池回收只切换后续会话，不关闭仍可能发送回调、取消或 DELETE 的旧会话客户端。

## Neon2API v0.1.42 修复连接池 PoolTimeout 泄漏、Miora 工具收口与全新 README

- `miora.acp._finish_shielded` 使用 `asyncio.shield` 配合 `anyio.CancelScope(shield=True)` 保护 `__aenter__` 异常清理、`__aexit__` 本地流关闭与 `rpc_frames` 后台 `_post` 任务收尾，杜绝 `asyncio.timeout` / `TaskGroup` 嵌套取消中断 `response.aclose()` 造成的 `httpcore` 连接池槽位永久泄漏；同时将 `MAX_ACCOUNTS` 提至 `1024`、`MAX_ACCOUNT_MODEL_CACHES` 提至 `512`、`UPSTREAM_MAX_CONNECTIONS` 提至 `256`，并将 `httpx.TimeoutException` 纳入 Miora 目录短重试。
- `miora.tools` 新增并行工具间缺失 `}` 补全（`_balance_call_separator` 修复 `},{"name":`）及收尾多余 `]` 清理（`_EXTRA_BRACKET_BEFORE_CLOSE_RE` 修复 `}]}]}`）；`miora.client` 同步覆盖云端 Windows 假路径二次覆盖提示（`Successfully overwrote file: /workspace/<盘符>:/`）及 `Error: File has not been read yet` 空沙箱错误。
- 重写精简 GitHub `README.md` 为独立现代项目 **Neon2API** 首页。

## Neon2API v0.1.41 品牌升级与亮暗自适应钛金图标

- 全量对外展示名称统一为独立项目 **Neon2API**（含 `web/index.html`、`Layout`、`LoginPage`、`FirstRunWizard`、`SystemReleaseHistory`、`FastAPI.title`、告警通知与 GitHub 文档），内部持久化文件名、会话 Cookie 与容器服务名保持兼容以确保平滑升级。
- 新增 `assets/logo-dark.svg` 与 `assets/logo-light.svg`，并在 `web/public/favicon.svg`、`Sidebar.BrandMark` 及 `README.md` 顶部同步接入亮/暗双色自适应钛金 `Neon` 图标。

## 2apis v0.1.40 Miora 括号前乱码字清洗与问题标题兜底

- `miora.tools._sanitize_outside_strings` 增加闭合括号内侧非 JSON 杂词清洗：在闭合字符串字面量之后（`_STRAY_AFTER_STRING_RE`）及相邻闭合括号之间（`_STRAY_BETWEEN_CLOSERS_RE`）剔除不属于 `[:,}\]]` 的孤立中英文幻觉字符（如 `"*"形}}]`、`}}形]}`）。
- `miora.tools._repair_schema_arguments` 在首次 `_matches` 未通过时递归清理嵌套字典/列表内未声明的 `None` 字段，并对要求 `question` 字符串但仅给出非空 `header` 的嵌套对象自动回填 `question = header`，随后再次通过完整 `_matches` JSON Schema 校验。

## 2apis v0.1.39 API Key 原地重置查看最新密钥与 Miora 结构化 JSON 容错

- `ApiKeyRepository.reset` 与 `POST /api/api-keys/{key_id}/reset` 支持原地轮换已生成的 API Key：保持 `id`、策略列、配额与历史 `key_usage` 关联不变，原子更新 `key_digest`、`preview` 与 `key_enc`（`Cache-Control: no-store`），并写入脱敏 `api_key.reset` 审计事件；前端 `KeyRow` / `ApiKeysPage` 新增二次确认重置弹窗并现场展示最新明文与 CC Switch 导入，`RevealKey` 在 `preview` 变化时自动清空旧明文以确保后续「查看」始终返回最新 Key。
- `miora.tools` 将零散正则收尾补丁升级为统一的字符串感知结构化管线（`_tokenize_json_strings` → `_sanitize_outside_strings` → `_truncate_after_envelope` / `_missing_closers`）：在字符串字面量外自动修复无引号 `key: primitive` 尾随伪属性、相邻键值/对象漏写逗号、尾随逗号与 Python `None`/`True`/`False` 字面量，在闭合字符串内转义裸控制字符，并按括号栈在 `tool_calls` 数组闭合 `}]` 或根对象闭合 `}` 处截断任意中英文杂词及复读文本；`parse_response` 与 `_client_call_fields` 对未声明的 `null` 值属性安全剥离后再执行严格白名单与 JSON Schema 校验。

## 2apis v0.1.38 Miora 嵌套括号补全、纯文本收尾放行与未知工具拒单自愈

- `miora.tools._missing_closers` 对字符串字面量平衡但末尾漏写 1~4 个 `]` / `}` 的工具信封按括号栈顺序推导缺失后缀（覆盖多层嵌套对象/数组末尾漏写 `]}`、`}}]` 等），并在 `_envelope_tail_candidates` 首选尝试；仅当解析结果严格为 `{"content", "tool_calls"}` 二键字典且通过客户端函数白名单与 JSON Schema 校验时采纳。
- `miora.client._ToolHandoff.only_unknown_caller_attempts` 判定本轮记录的尝试是否全部来自云端不存在的 `caller__*` / 已声明非原生工具或未知客户端工具文本通知：若是且 `parse_response` 已校验通过非空纯文本最终回答（`tool_choice="auto"`），`validate_recovery` 允许纯文本收尾而不再误报 `missing_client_proposal`；任何曾触碰真实云端原生工具的回合仍必须以客户端函数提案恢复。
- `prepare_prompt` 明确覆盖有/无 `caller__` 前缀的未知工具提示并禁止再次发送原生 `tool_use` 块；`MioraClient._stream_session` 在尚未向调用端产出可见事件（`CONTENT` / `REASONING`）且仅因未知客户端工具尝试被上游 `UpstreamIncompleteResponse`（如连续未知工具后的 `stopReason="refusal"`）中止时，自动附带纯文本提醒新开隔离会话单次重试。

## 2apis v0.1.37 Miora 工具收口、无进展拒单换号与分组作用域锁定

- `miora.tools._client_call_fields` 允许工具提案对象在 `name` + `arguments`（及扁平内联形式）旁携带 `timeoutMs` / `timeout_ms` / `timeout` / `call_id` 元数据键并自动忽略，若额外同级键全部属于该函数已声明 `properties` 则合并进解码后的参数对象，其余未知键仍拒绝为 `invalid_call_shape`。
- `miora.client` 扩展四项原生工具隔离恢复：① `_is_tool_use_error_text` 与 `_is_sandbox_tool_error` 覆盖无 `<tool_use_error>` 包裹的 `Error: ... ENOENT / not accessible / does not exist` 裸路径错误及仅带 `tool_error_code` 的 `failed` 回执；② `_ToolHandoff.observe` 将 `kind=="other"` 且 `title` 命中 `declared_names` 的非原生工具与 `caller__*` 一致免挂起；③ `consume_unknown_caller_notice` 同步将同子步处于 `pending` 或 `denied` 的未决尝试置为 `reconciled` 并归零 `pending`（迟到 `failed` 回执不再重复递减）；④ 零进展 `UpstreamIncompleteResponse` 自动清空缓存 `account.runtime_id`。
- `executor._credit_turn_failure` 在未出帧零进展拒单复探确认仍有正余额时返回 `_ZeroProgressTurnFailure`（`ErrKind.SOFT`），对该卡死账号施加短冷却（保持 `enabled=1`）并在同一请求内轮换同组健康账号、迁移会话粘性。
- `auth.group_binding.resolve_effective_provider` 在密钥 `provider_binding==""`（自动）且限定分组/账号范围时，若有效候选全部属于同一渠道则自动收敛生效渠道，确保分组密钥严格隔离在组内且自动获得单渠道专属目录预检与超时策略；前端 `KeyRow` 同步展示分组推导渠道或「按分组限定」。

## 2apis v0.1.36 Miora 长上下文工具 JSON 尾部容错修复

- `miora.tools._load_json` 扩展工具信封尾部有界修复（`_envelope_tail_candidates`）：在严格 `json.loads` 失败且处于信封解析模式时，兼容 `]` 前多写 1~2 个右花括号（`}}}]}` / `}}}}]}`）、`]` 后多余或缺失外层 `}`（`}}]}}` / `}}]`）、以及 `]` 与 `}` 之间或信封末尾附带的短幻觉词/停止标记（如 `}}] switch}`、`}}]}` 后跟 `</s>`）；仅当修复结果严格为 `{"content", "tool_calls"}` 二键字典且 `tool_calls` 为列表时采纳，后续函数白名单与 JSON Schema 强校验保持不变。

## 2apis v0.1.35 Miora 空流自动换号、静默工具防挂起与版本历史分段

- Miora ACP 在尚未产生输出进展时若收到 `Empty stream: upstream ended the turn with finish_reason=error before emitting any model token` 文本通知，按上游瞬态节点故障抛出 `MioraHTTPError(502)`（`SOFT`），由执行器在同一请求内轮换可用账号而不禁用目标模型；工具模式下若缓冲区已有模型输出后才收到尾部 `429/489 rate limit exceeded` 分片，跳过追加以保留已生成的合法 JSON 信封。
- `_ToolHandoff.observe` 对 `title` 以 `caller__` 开头的云端不存在工具尝试直接登记为 `failed`（`pending` 不递增）并忽略其后续无输出预览帧，防止上游静默丢弃未知工具调用且不发文本回执时误触发 `pending_at_terminal`；回合末仍经 `validate_recovery` 强制校验客户端提案。`prepare_prompt` 明确禁止在收到 `(eval): parse error` 等容器 Shell 报错后执行 `uname`/`pwd`/`which`/`ls` 环境探测。
- 管理台 `SystemReleaseHistory` 在系列内按每 5 个补丁版本一段（`v0.1.1 – v0.1.5` 等）生成二级可折叠分段，折叠时提示包含当前安装版本的分段。

## 2apis v0.1.34 Miora 免审工具同轮自愈增强与休眠容器自动唤醒

- Miora `default` 模式下云端仍可能免审执行原生 `Bash` / `Write`：`_ToolHandoff` 与 `_is_sandbox_tool_error` 新增三类无数据泄漏的同轮容错（① `is_error=True`、`exitCode!=0` 且 `stdout_bytes=0` 的空输出命令报错；② `in_progress` 阶段经 `rawInput.command` 核验为无变量/管道/重定向的纯字面量 `echo`/`true`/`:` 短占位；③ 写入 `/workspace/<盘符>:/` Windows 假路径的固定回执），全部归入已失败原生尝试并在回合末强制经 `validate_recovery` 校验合法客户端函数提案；`prepare_prompt` 同时明确禁止在 `caller__*` 报不存在后剥离前缀调用原生工具。
- `MioraClient._runtime` 在复用缓存 `runtime_id` 遇到 `404` 或返回缺少 `acpLink` 的休眠状态时，自动清空旧 `runtime_id` 与 `catalog_session_id` 并调用 `POST /api/ai/cloud-agent/runtimes` 重新唤醒；目录拉取与推理前置控制阶段遇到 `UpstreamProtocolViolation` / `AcpHTTPError` 时同步清除失效 `runtime_id`。

## 2apis v0.1.33 Miora 工具深度收口、489 探额暂停、CodeArts 并发优化与明细置顶

- Miora `_ToolHandoff` 与 `_is_sandbox_tool_error` 扩展覆盖免审只读工具的列表型 `Search path does not exist` 空回执、仅含 `/workspace/` 前缀的容器路径枚举、零副作用 `echo` 占位（`exitCode=0`、`stderr_bytes=0`、`stdout_bytes<=16` 且匹配受控占位字面量），以及已声明工具或 `caller__*` 的单条/多条连续拼接 `does not exist in the current tool set.` / `not found in agent cli.` 纯文本通知（无论有无前置 `tool_call` 事件均清空子步草稿并强制后续经过 `validate_recovery` 校验）。`tools.parse_response` 修正 `_STRUCTURED_REPLY` 换行转义并支持从前置说明文字或尾部 Markdown 代码块中提取非空 `tool_calls` 信封，仍严格执行白名单函数与 JSON Schema 校验。
- Miora 付费模型在零输出进展下抛出的 `429/489 rate limit exceeded` 标记 `may_be_credit_exhausted=True`；`executor._credit_if_exhausted` 对带该标记的 `SOFT` 错误执行去重现场探额，确认为零余额时立即落库自动暂停并转 `CREDIT` 轮换，仍有正余额时保持 `SOFT` 冷却轮换。`account_models` 对 Miora 的 `UpstreamProtocolViolation` 与 `TimeoutError` 一致采用 15 秒短重试 TTL。
- 调度器新增 `CONCURRENCY_PER_ACCOUNT_PROVIDERS = {"codearts"}`：CodeArts `TM.00001041` 单账号并发会话打满不再触发跨账号 `_concurrency_burst` 的 300 秒整组封顶升级。
- 管理台「用量统计」页将 `EventsPanel`（请求明细）移至 `PageHeader` 正下方置顶展示。

## 2apis v0.1.32 Miora 工具防误拦、图片多模态、限流换号与日志复制

- Miora 工具桥在 `Client functions` 中为客户端函数名添加 `caller__` 前缀隔离同名原生工具（保留末尾 `Available caller function names` 原名清单），响应解析器自动将已声明的 `caller__<name>` 还原为 `<name>`。`_ToolHandoff` 忽略 `rawOutput=None` 的 `pending`/`in_progress` 流式输入预览帧，允许吸收免审只读工具在空 `/workspace` 沙箱产生的 `<tool_use_error>` / 空搜索提示及 `'Tool "caller__..." does not exist in the current tool set.'` 文本回执，继续由 `validate_recovery` 强制校验后续客户端函数提案；任何含真实云端文件输出的事件仍阻断。
- Miora 适配开放内联 `data:image/...;base64,...` 图片输入（校验 base64 合法性与 10 MiB 上限，转为 ACP `image` 块发送，`Conversation JSON` 中替换为 `image_index` 占位不修改调用端入参；外链图片 URL 与音频/文件仍返回 400 `CAPABILITY`）。`catalog_models` 按上游 `supportsImages` 填充模型及对应 `miora-<tier>` 的 `supports_images`，向明确 `supports_images=False` 的模型传图时在发起 ACP 会话前返回 400。
- Miora ACP 流在尚未产生有效输出进展前收到 `429/489 rate limit exceeded` 文本分片时，转为 `MioraHTTPError(429)`（`SOFT`），由执行器冷却当前账号并在同一请求内轮换可用账号；已有输出进展后的普通正文不误判。
- 管理台服务端日志页按整秒对持久化整数秒快照与 SSE 浮点秒实时行去重；点击归属徽标时仅将纯账号（`credential_name ?? credential_id`）写入剪贴板并填入关键字过滤该账号日志。

## 2apis v0.1.31 Miora 工具兼容、CodeArts 压缩与日志归属

- Miora 工具桥在 `Client handoff` 明确区分历史消息中的字符串 `arguments` 与出站直接 JSON 对象，同时解析器兼容扁平字符串 `arguments`、已声明属性的顶层平铺参数、字符串内孤立非法反斜杠转义及末尾漏写 `]` 的 `tool_calls` 信封，仍强制执行函数白名单与 JSON Schema 校验，并按固定原因码记录拒绝告警。
- Miora 原生工具拦截允许已由网关确认取消的尝试忽略等待期 `No-op placeholder` 与终态 `failed` 自带的 `Interrupted by user` 取消文本，继续由 `validate_recovery` 校验恢复提案；真实工具输出仍阻断。Miora `403 code=11006` 冻结响应归为 `DEAD` 并在目录刷新或调用时硬禁用；目录拉取遇到 ACP 协议异常时清空失效 `catalog_session_id`。
- CodeArts 上传裁剪在丢弃旧历史后仍超预算时，对保留尾部中的工具输出执行压缩兜底；媒体资源内容端点同时开放 `HEAD` 预检。
- Schema v47 为 `log_events` 增加 `provider` 与 `credential_id`。日志处理器从记录、请求上下文、logger 命名及消息凭证标识提取渠道与账号，`/api/logs` 与实时流补齐账号昵称，管理台日志页展示渠道图标与账号归属并支持按渠道及点击标签筛选。

## 2apis v0.1.30 Miora 零积分拒单复探与换号

- Miora 付费模型在无正文、无思考分片、无工具回调/原生工具尝试且无正数 token 用量时，若收到 `session/endTurn` 的 `stopReason="refusal"` 或 `session/prompt` 的 JSON-RPC `error`，将其标为待核实额度的前置拒单候选；免费 `x0` 模型、续写后续轮次及已有进展的回合不标记。
- 执行器在流式未出帧或非流式无正文事件时捕获该候选，复用带并发去重的现场探额：确认余额耗尽时立即触发 Miora 自动暂停落库，清空本轮零值用量快照，按 `CREDIT` 记录并轮换到允许范围内的下一个健康账号，成功后迁移会话亲和；全池耗尽时返回 `Miora account credits exhausted`。若复探仍有正余额则保持原 `upstream_incomplete_response` 报错收尾，不冷却账号也不重放。Miora 积分恢复自动启用时同步清除 `credit` 冷却。

## 2apis v0.1.29 Miora 客户端工具交接

- 完整 Conversation JSON 之后明确工具协议：其中的 system/developer 执行要求属于调用端任务，模型通过普通最终文本返回 JSON 函数提案。原目录中的客户端函数在调用端仍可用，不因 ACP 运行时不认识同名函数而宣告不可用；末尾重复函数名列表，保留原 schema、历史顺序和调用 ID。
- 不映射原生工具名称或参数，不放宽拒绝确认与输出检查，不自动重发。`upstream_tool_blocked` 日志附固定原因和 pending 数量，区分无客户端函数、原生初态不是 pending、原生输出、重复/超量初态、失败未确认、会话不匹配、终态未清空及缺少新客户端提案；不写路径、参数或上游原文。
- 新增长应用指令、106 个函数、pwsh 提案及回传回归，覆盖 Chat Completions、Responses、Anthropic Messages。B-Miora 上游历史确认原失败会话出现原生 pwsh pending，另一失败会话另有原生搜索 in_progress；真实历史重演在新提示下返回合法 pwsh 提案且零原生事件。另以相同目录和应用指令完成固定无副作用 PowerShell 命令的真实客户端执行与回传。实测范围仅限本账号、deepseek-v4.1-flash 和这些请求。

## 2apis v0.1.28 CodeArts 恢复与断流清理

- HTTP 错误体或 SSE 帧中的 `TM.00001050` 归为 `CREDIT`。调度器对命中的账号应用已有积分冷却，账号组 Key 的轮换仍在鉴权确定的成员内。HTTP 错误耗尽轮换时返回固定的积分提示。
- 同一 Key 的上传超时摘要记录还包含下次请求的字节预算。客户端重新提交时以更小预算裁剪旧历史，签名与发送使用同一请求体；再次超时继续降低预算，最低为 256 KiB。保护部分无法缩小或压缩后内容仍相同时返回受控错误。预算设为 0 时保留重复上传保护。
- CodeArts 流包装在正常结束、异常和客户端取消时显式关闭内层流，随后释放 pacer 名额。断连记录增加阶段数据，完整终帧后的关闭仍按成功记录。
- Linux Docker 主机可部署 CodeArts BBR 路由 helper 和 systemd timer。helper 根据 DNS 和当前容器的默认网关恢复目标路由，仅清理自身协议 186 管理的旧路由。

## 2apis v0.1.27 CodeArts 长对话上传保护

- 在签名前序列化最终请求，并按 `CODEARTS_UPLOAD_MAX_BYTES` 校验 UTF-8 字节数。超限时压缩较旧的纯文本工具输出，随后按完整消息组从旧到新移除内容。保留系统指令、最新用户消息和至少最近四条消息。保留部分仍超预算或旧版协议请求超限时返回 `upstream_upload_too_large`。
- `WriteTimeout` 后按认证 API Key ID 和实际出站请求体的 SHA-256 在进程内记录两分钟。匹配时返回 `upstream_upload_repeat`，不调用上游。缓存最多 4096 项，仅保留摘要和到期时间。两类拒绝均复用不可重发路径，避免修改凭证状态。

## 2apis v0.1.26 CodeArts 上传超时处理

- CodeArts 客户端收到 `httpx.WriteTimeout` 时抛出 `UpstreamUploadTimeout`。上游是否已收到请求未知，因此复用不可重发的回合失败路径结束本轮，跳过账号和模型重试，保留账号状态。
- `upstream_upload_timeout` 作为独立的统计类型和公开错误码。HTTP 响应头尚未发送时返回 504，已发头时发送协议错误帧。上传失败日志依靠现有请求 ID，另记序列化请求的字节数和耗时，不记正文或凭证。
- `upstream_idle_timeout` 原有的统计类型也用于已出帧后的流式错误码，保留已上报用量。

## 2apis v0.1.25 CodeArts 工具续轮与冷却修复

- `/v1/responses` 将同一批的函数调用合并成一条 `assistant.tool_calls`，保留调用和结果各自的顺序。结果按 `call_id` 匹配当前批次，缺少调用、重复结果或在批次完成前开启下一轮的历史返回 400。
- CodeArts 流内的 `InferHub.ModelArts.81001.400` 属于 `INVALID`。调度跳过该渠道的剩余凭证，按现有请求参数错误逻辑收尾或尝试允许的其他渠道。凭证失败计数和冷却时间不受该错误影响。

## 2apis v0.1.24 账号凭证重新提取

- `POST /api/credentials/{id}/refresh` 主动续签单个账号，复用维护队列、凭证锁和轮转落库流程。响应只报告结果。
- `PUT /api/credentials/{id}/credential` 验证渠道和凭证格式后原位替换。若新旧凭证提供可比对的上游身份，拒绝账号不一致的更新。
- 管理员也可启动带 `credential_id` 的渠道授权。轮询、粘贴回调和 TRAE 浏览器回调均绑定目标账号，验证同一上游身份后就地保存并安排额度探测。

## 2apis v0.1.23：Miora 工具交接与分组日志修复

- Chat Completions、Responses、Anthropic Messages 统一走文本函数桥，不根据 Agent 名称分支。每轮发送完整保序历史，批量工具回传按调用 ID 消费已有结果；“继续”延续原任务，不重复成功调用。
- ACP 原生工具的 pending 通知不立即终止有客户端函数的回合。传输层拒绝 session/request_permission，只有成功确认拒绝回执后才发送本地 AcpPermissionDenied 信号；信号与当前 sessionId、toolCallId 对应，不能由上游伪造。
- 工具桥要求 pending → 已确认拒绝 → failed，拒绝缺失标识、执行中/完成状态、原生输出、重复/孤立通知、超过 16 个原生尝试及未完成回合。失败前和待审批期间的正文草稿全部丢弃；已知用量保留。正常终态后只能放行新生成并校验通过的客户端函数，恢复阶段禁止网关注入的媒体工具。
- 原生名称/参数不转换为本机调用。客户端工具白名单、schema、tool_choice、并行限制仍由现有解析器校验，执行由调用端完成。无客户端工具、tool_choice=none、只有文字或错误终态时不伪造恢复，不重发已提交推理。
- 未注册的文件/终端回调返回 JSON-RPC -32601；权限请求返回 cancelled。拦截日志仅记录固定错误码及客户端函数布尔值，沿用请求 ID，不记录路径、参数或上游原文。
- 回归覆盖三种 API 的流式工具交接、真实临时文件读取和回传，以及六个函数的批量回传（末尾是工具消息或“继续”）。此前 DSH 日志能确认原生工具拦截，但没有上游 ACP 帧；这些模拟回归验证协议行为，不代表所有 Miora 模型都能在拒绝后重新生成提案。
- 分组/账号 Key 的未提交失败只从当前候选快照归因，不借全池已注册渠道的首项填充渠道名；找不到匹配渠道时保留 `-`。无选中凭证的记录保留鉴权时的全部 Key 分组，已选中凭证仍按账号与 Key 分组交集记录。回归模拟暂停的 CodeArts 分组及可用的外部分组、CodeBuddy 账号，确认流式/非流式均零越界调用，日志显示 CodeArts 与原分组。

## 2apis v0.1.21：Miora 本地函数提案可选元数据

- 文本工具桥允许标准嵌套函数提案附带可选 `id` / `index`，但不采信其值，仍由网关生成 ID 和顺序，保留工具白名单、schema、并行限制与云工具拦截。回归覆盖网关拒绝后由客户端发起的新一轮请求，不启用自动重放。

## 2apis v0.1.20：Miora 本地工具兼容与模型目录更新

- Miora 文本工具桥接受已声明函数的标准嵌套 `function` 提案，严格解析字符串参数，沿用 schema、tool_choice 和并行约束，由网关生成调用 ID。模型只提案；客户端执行并回传，原生云工具拒绝策略不变。
- 目录启动预热按快照年龄判定，与周期、手动刷新共享同一任务入口和并发保护。侧栏按任务的有效周期判断陈旧，后台刷新失败保留原目录与时间戳；模型页允许管理员手动刷新并立即重读。

## 2apis v0.1.19：Miora 连续权限拒绝后的异常收尾

- 已提交的 ACP 回合发送云工具拒绝并收到回执后，后续 HTTP、传输、协议错误或回合超时使用 `upstream_incomplete_response` 收尾，不换凭证重发，保留用量。拒绝回执的 HTTP 200 JSON 或 SSE 正文若含 JSON-RPC `error`，也不算确认成功。清理仍尽力取消并释放连接；不更改正常终态或云工具拦截。

## 2apis v0.1.18：Miora 工具回合不重发

- 已提交的 ACP prompt 中，云端工具拒绝回执最多等待 5 秒，同时受原回合期限限制。传输、HTTP、协议异常及超时以 `upstream_incomplete_response` 结束，不惩罚账号或重发；仍尽力取消并释放连接，不更改云端权限。
- 上游返回不符合声明的客户端工具提案时返回 `upstream_invalid_tool_response`，不交付非法提案、不换账号或重发。两条路径都保留已知用量和零值；未发流头时返回 502，已发流头时发送协议错误帧。

## 2apis v0.1.17：账号维护、官方镜像与 Miora 容错

### Miora 终态与用量

- ACP `usage_update` 优先使用有效的标准字段，失效时尝试别名；嵌套 `usage` 不是对象时读取顶层字段。忽略越界计数，不用上下文占用量代替实际 token 用量。同一轮只采用最后一份有效用量快照，跨轮才累加；零值与缺失不同。Miora 失败或缺失终态，以及续写未完成，统一返回受控错误，不交付残缺工具提案或再次提交。云端工具拦截不变。

### 全渠道账号维护有界队列

- 周期任务逐张凭证准入，手动与批量凭证维护共用同一队列；先分配全局、渠道与凭证名额，再执行上游操作，跨渠道可绕过被饱和渠道阻塞的等待项，同一凭证不并行。一次探测/签到批量请求最多四项同时争抢名额；客户端断开或达到 8 分钟排队期限时，不再开始未执行项，已开始的操作仍正常收尾。导入/OAuth/签到后探测只保留有界 ID 待办和一条消费协程。仍保留原有节流、签到退避与轮转落库保护。
- 管理员可通过热更配置设定全局 1–16、单渠道 1–8、待办容量 16–4096；下调不取消在途。`GET /api/tasks` 提供非敏感计数，日志分类不记录凭证和 Token，无需新增库表。独立定时任务不会等启动账号扫描完成才开始计时；关闭时取消首轮剩余扫表任务，已提交的票据轮转仍等结果落库。

### 官方发布镜像就绪门槛

- `main` 的 CI 与镜像发布是独立流程。官方仓库镜像不可拉取或提交校验不符时，在切换前终止并保留旧服务，不启动 BuildKit；非官方仓库仍走受限本地构建。固定 SHA、备份、探活与回滚仍沿用原门槛。

## 2apis v0.1.16：Miora 空终态与付费重放控制

- 无有效正文或合法客户端函数结果的 Miora 终态不是成功；云端工具事件继续拒绝。两个错误均带受控标识、保留已知用量，不冷却账号，不自动换号或转回退模型。GPT 6 Astra 在 Miora 通道不自动续写 `length`，其他路由不变。

## 2apis v0.1.15：更新页版本历史

- 更新页在操作卡片下展示前端内置的 2apis 官方发布简介，按语义版本的前两段自动分组、倒序显示，并通过原生折叠组件按需阅读。即使更新助手未连接也可查看，不新增接口，也不从 GitHub 在运行时加载发布内容。发版时更新 `web/src/lib/releaseHistory.ts`。

## 2apis v0.1.14：更新助手优先使用官方预构建镜像

- 官方仓库更新在校验固定源码提交后，按完整 SHA 拉取 GHCR 镜像，检查 OCI 来源与 revision 标签后用本地不可变镜像 ID 切换。其他仓库或无法验证镜像时仅走原有资源受限的 BuildKit；切换前仍复查 main/CI，保留备份和回滚。Buildx 资源耗尽仅显示受控诊断，不公开 Docker 原始输出。

## 2apis v0.1.13：聊天出口一致性与 ACP 清理

- Playground 的会话身份仍不生成 API Key，由共享聊天出口只扣用户配额；媒体模型端点校验优先使用本次明确允许的账号目录。会话推理遵从网关暂停与非流式保活，目录仍可浏览。响应拥有者接管前的异常和取消均归还并发租约。即使 Key 未绑定账号，回退模型也必须同时通过 Key 和用户白名单；只授权兼容组别名不等于授权其成员。
- ACP 按 RPC ID 区分迟到响应；控制调用退出时显式关闭生成器。拒绝服务端回调后继续检查已确认的 GET `endTurn` 和 POST EOF，不批准工具，也不将失败终态视为成功。
- Miora ACP 失败日志记录 RPC 阶段、受控错误码或终态类别，以及超时耗时；不记录上游错误正文，不自动重发已提交的推理。
- 读取旧库凭证和兼容接口请求时，在 JSON 解码前检查嵌套深度。异常深层请求返回 400；异常深层凭证不会拖垮导出线程，批量导出失败仍不会发送部分文件。

## 2apis v0.1.12：Miora 模型清理

- 渠道级下架规则按模型归一名匹配，只排除 Miora `gpt-6-sol`，用于新旧目录、请求校验和探活，不删除历史用量或影响其他渠道同名模型。未确认工具能力的超时路由不下架。
- 图片和视频继续沿用原端点与账号权限元数据，管理台标示「媒体专用」。

## 2apis v0.1.11：远端备份与账号生命周期

- 远端备份只接受管理员访问，写操作检查 CSRF。配置以加密文件原子保存，计划状态跨进程重启保留；日历时区决定下次执行，错过的执行点合并补跑一次，手动任务不影响计划。上传复用 SQLite 一致性快照，目标隔离失败，私有文件按稳定实例目录和严格命名识别；恢复复用现有校验、暂存和启动前切换机制。运维日志按固定 logger 分类，敏感传输异常不下发原文。
- 批量导入按渠道和规范化凭证/稳定账号身份判重，区分库中已有与批次重复，不覆盖账号、标签、分组或上游票据。账号页用非模态动作菜单，变更执行结束即解除页面禁用，缓存后台刷新。
- 所有渠道的账号可从行动菜单修改本地 `nickname`。写入单行展示文本并记录操作与目标，不改上游凭证、账号标识或分组；列表、选择器及单条／批量可重导入 JSON 统一读取保存后的值。无需迁移 schema。
- Schema v45 为 Miora 添加自动暂停时间，不回填历史手动暂停。额度写回与生命周期变更在同一事务；新近、可信的零余额才开始计时或触发删除，积分恢复自动解除暂停，人工切换解除原计时。只记录非敏感账号、积分和词元信息，保持原有日志脱敏规则。

## 2apis v0.1.10：Miora 官方头像

- 使用官网 Apple Touch Icon 的原始 180px 图片作为本地品牌资产，集中由 ProviderIcon 渲染并保留尺寸、类名、装饰性无障碍语义；不增加外站请求，不改变 CSP。

## 2apis v0.1.9：导入元数据与分组归属展示

- 单个凭证解析区分导出包装层与上游凭证，包装层 nickname/tags 通过导入表单和 API 客户端传至现有后端接口；非空手工昵称优先，未填写则使用导出昵称。原始凭证和既有账号合并的标签保留规则不变。
- 分组编辑器根据同渠道分组列表构建账号到分组名称的映射，在每个可选账号后展示全部所属分组或「未分组」。支持多组成员关系，不改变勾选、保存、权限和调度语义。

- 批量导入按解析后的渠道分别指定目标组，复用分组 CRUD 端点。成功条目的 ID 追加至最新成员列表并使用 expected_updated_at；新组在该渠道有成功条目后创建。已提交成功的分配不随其他组重试，失败分配保存账号 ID 与目标快照，只重试分组操作。跳过及失败项不分配，默认不分组。窗口内可立即创建空组、改名与确认删除；删除不删账号，操作后刷新页面分组缓存。

- 鉴权后采集 API Key 所绑定分组的 ID、名称及成员快照，统计写入只保留与实际 credential_id 相交的组 ID/名称，不保存成员列表、不按账号其他分组归属。usage_events 新增 group_attribution JSON 列，schema v44 幂等补列，旧记录 NULL；组名/成员/Key 后续改变或删除不重写历史。分页、实时流、CSV 共用归属数据；前端明细在渠道/凭证后加分组列，无归属或旧记录显示「—」，不增加计量次数。

## 2apis v0.1.8：仓库入口与 ARM64 部署

- 管理台顶栏项目仓库链接改为二次开发仓库 `a06342637/2apis`，保留原项目作者与许可证。
- 发布流程安装固定 SHA 的 QEMU 动作，生成 Linux AMD64 / ARM64 双架构版本与 latest 镜像。
- 新 VPS 使用原生 ARM64 镜像和 Cloudflare Tunnel HTTPS 域名，保留私有回源与主机更新助手。

## 2apis v0.1.7：更新过程可观察性

- Deployment 在固定提交获取、源码校验、构建器准备、镜像构建与收尾时报告固定步骤说明及阶段里程碑，不解析或向应用暴露 subprocess 输出。
- 每个更新 worker 的活动线程在长步骤中每 15 秒追加明确的等待报告，退出与异常均回收线程。StateStore 按 job ID / running 状态隔离迟到报告；日志有界 300 条，步骤起始时间仅由实际步骤变更推进，心跳不推进百分比。
- 公共状态新增可选 step / step_started_at / heartbeat_at 及 server_time；不改变更新权限、备份、目标 CI 校验和回滚语义。旧持久化任务缺少新字段时保持可读。
- 前端按主机时间和同步后的本地间隔计时，区分状态同步与 worker 活动，失联时保持既有任务并重连。构建耗时无法按字节估算，百分比明确表示阶段；手动阅读历史日志时暂停自动滚动。
- 链接获取显示等待时间并支持无 state 时取消；20 秒 UI 截止只结束当前代次，仍接收迟到结果以取消其服务端 state，不丢弃明文链接后继续使用旧会话。旧请求的 finally 不清理新一轮计时器，卸载及取消均回收计时器。
- CodeBuddy OAuth.start 将连接上限降至 8 秒并以 15 秒整轮截止保护，截止转换为可重试传输超时，响应完整验证前不登记 state。登录 UI 使用受控中文说明连接失败；保留国际/国内独立端点与既有 state 归属规则。
- 国际站 HTTPS 默认端口的 www.codebuddy.ai 连接失败时，直连 transport 改用已验证的官方 api.codebuddy.ai 地址，保留逻辑 URL、Host 和原 TLS SNI。只捕获连接建立失败，读写错误/HTTP 错误不回放请求；缓存选择 300 秒后重新尝试原入口。原授权 URL、Cookie 归属和账号域名不变，国内端点、非默认端口和显式代理不改变路由。

## 2apis v0.1.6：模型调用停滞与容量调度

- 单条及已选账号批量导出共用二级目的地选择：JSON 文件下载或系统剪贴板复制，复用原导出 API/JSON 数据，不扩大敏感字段和访问权限。成功复制才提示已复制；失败不触发下载或假成功，保留所选账号。
- 选择栏「删除」分为普通批量删除和「无额度账号删除」。后者使用 `delete_zero`：渠道解析器提供独立的零余额证据，不使用健康分、缺字段补零、夹紧/舍入的展示值；schema 46 为每次可信归零生成新的观测标识，老数据默认 NULL。只复查已确认选择且标识匹配的账号，逐个出网；不跨网络持 SQLite 写锁。复查后在同一写事务核对凭证快照（含票据与观测版本），仅确认仍为零才复用单删，否则更新恢复的正余额或返回跳过原因。
- 普通批量删除保留独立确认流；选择/筛选改变撤销旧确认。批量端点新增 delete 动作，沿用 operator/CSRF、去重保序和 200 项上限，复用单删仓储及冷却清理；按 ID 隔离失败，前端只取消成功项选择，失败项可重试。每条成功删除记录目标并追加汇总，审计异常不改变已提交的删除结果。

- Pacer 提供只读最短等待快照，不占名额、不推进随机间隔和滑动窗口；Miora 在无有效会话亲和或手工 pin 时先收窄到等待最短的账号，再按原轮询/负载规则选取。真实准入仍持锁核验，全池在途满时保留有界等待。
- 容量子集不覆盖原始可用池：半开探测拒绝选中账号后，从其余完整候选重新排序，避免遗漏等待稍长但健康的账号。共享取帧 reader 在 shield 中取消并等待在途任务，已完成异常也被取走；finally 关闭源流，取消 scope 不会中断上游异步清理。
- Miora 每窗口请求次数默认改为 0，仅关闭未经确认的每分钟 3 次本地限制；单账号串行与最小间隔、真实429冷却和换号继续生效，显式环境或热更窗口限制保留。
- Miora 节流准入与共享运行时锁每次最多等待 60 秒，排队超时在发起推理前发生，使用零惩罚异常并遵守原换号预算，不冷却健康账号；取消等待不会归还其他请求的名额。
- 首事件和空闲截止默认 120/300 秒，慢首字保留余量，显式 0 仍可关闭；非流式逐事件使用同一计时器，隐藏思考仍算上游进展，空事件不能刷新截止。超时先取消在途读取并关闭上游，再释放账号租约；非流式部分结果未提交时可安全轮换。
- 非流式收集到 ERROR 后立即停止读取，复用 aggregate 的既有错误分类/冷却/轮换，不等永远不结束的 EOF；正常 FINISH 后的 usage 仍按原事件顺序读取。
- ACP 通知 GET、期待结果的推理/控制 RPC POST、无需新 RPC 结果的回调 ACK/取消/DELETE 分池；后两类分别使用流式与短请求超时，按凭证代理复用并由现有客户端关闭全部池。满载通知流或 prompt SSE 不再阻塞初始化或回调拒绝，无需重放推理。
- SSE 专用响应持有首帧源和预取任务，在 ASGI 响应头发送异常或取消时也显式收尾；反复早期断开不依赖生成器 GC 回收名额，不改变 JSON 出口语义。

## Miora 多账号调度与流式终态复核

- 批量解析邮箱边界允许紧贴花括号；JSON 对象与严格的原始 Cookie 包装均逐记录解析，邮箱写入既有 `nickname`，不引入新 schema，也不跨记录拼接票据。
- 纯 Miora 可用池复用现有轮询与在途计数；无显式会话身份、无历史的首次请求不沿用消息前缀亲和，相同首次提问仍分摊。有效会话亲和在绑定范围内保留，换号仍受账号可选状态、模型权限、已尝试集合、绑定范围和半开探测约束。其他渠道默认排序保持原语义。
- 无显式会话标识的亲和使用消息前缀启发式，无法可靠区分完全相同前缀的并行对话；这类客户端需传独立 conversation_id 或会话头。完整历史仍转发，前缀亲和不授予跨绑定或跨模型权限。
- Miora 已知余额耗尽作为当前模型的准入条件，明确零倍率聊天模型例外；未知余额和四舍五入为零的正余额健康度不冒充耗尽。既有 `cooling_kind` 传入候选，x0 仅豁免 CREDIT 账号冷却，本地惩罚镜像使用同一口径，其他约束保留。5xx 使用短软冷却，仍优先保留响应正文能证明的信用额度与模型权限错误分类。
- ACP 远端取消不映射成功完成；GET 与 POST 的终态共同校验，失败终态不能被另一通道的成功结果遮盖。错误事件后立即结束，缓冲工具 JSON 不得再转换为待执行工具。首字节前轮换和部分输出后的错误传播分别验证，避免重试拼出重复回答。 同会话的有效正文或思考才刷新 ACP 推理 300 秒空闲期限，单轮最多 1200 秒；控制请求保持原绝对截止，通用超时不变。POST 读断时允许 GET 明确的长度终态并保留原始结束原因。公开 SSE 标明不应缓冲或转换。普通 Markdown 正文引用工具示例不变成调用，不放宽独立工具信封的校验。

## 本地任务复核与补充修复

- Miora Cookie 导入补全同份 Cookie 的刷新票，显式刷新票优先，避免丢票导致暂停账号无法继续预刷新。
- 会员到期展示复用 `quota_detail.miora_subscription.expires_at`，按北京时间显示到期时间与动态剩余时长；临期阈值为 7 天，免费或未确认的数据不生成会员倒计时。
- Miora 积分包来自官方 `POST /api/miora-billing/overview/packs`，按 `subscription` / `topup` / `gift` 分组保留各包金额、消耗与独立 `endAt`，映射已有额度包与临期阶梯。包明细不可用时只使用上游已确认的 `nextExpiring` 汇总，不生成虚假的原始包总额；未提供日期的包保持未知。
- 批量文件导入使用读取代次，忽略被后续选择替代的结果或错误；读取期间禁止提交，提交期间锁住重复操作与关闭。
- 批量凭证导出的解密、编码和审计移到工作线程，编码持线程锁；请求取消不会放开仍在运行的编码锁。
- 更新恢复在构建阶段按本项目的完整容器名回收 BuildKit，不依赖助手私有的 buildx 注册目录；失败保留可重试的恢复状态，避免误回滚仍健康的旧服务。

## 2apis v0.1.5：选中凭证批量导出

- 复用凭证页选择集合与当前筛选交集，分组/渠道全选和跨组重复成员均只导出实际选择的账号；下载完成不清空选择，执行期间阻止重复操作。
- 新增管理员/操作员及 CSRF 保护的 `POST /api/credentials/export`，`ids` 去重保序，复用单条 `export_entry` 的字段脱除规则，输出可批量导入的 JSON 数组；异常时不返回部分文件。
- 数量与 UTF-8 编码文件大小有界，响应为 attachment/no-store；审计只记录账号 ID 与数量，令牌不进入日志。此次无数据库 schema 变化，也不触发账号刷新或上游请求。

## 2apis v0.1.4：目录权限与管理界面

- 模型弹层独立支持 hover 预览与点击固定，整层按 Radix available-height/width 和视口限高，内容与官网详情共同滚动；保留 Escape、外点关闭和焦点恢复。
- Key 表格合并为五组信息，保留完整策略、用量、时间与操作；二级账号组仅改变显示位置，成员选择使用同一 Set，未归组和空组可见，viewer 不推断未下发的成员。
- 普通输入使用 autocomplete=off、稳定独立 name 与密码管理器忽略提示；搜索为 search 类型，凭证/JSON 表单隔离，显式登录语义不变。Miora 代码块使用现有 Clipboard API/fallback，并反馈复制结果。
- Model 增加 required_account_tier/account_available/account_unavailable_reason 元数据。完整展示目录与可路由账号目录缓存分离，明确 false 不进入执行缓存；混合池显示可用性取当前允许账号的并集，每个 Key 实际选号仍按其 CID 目录判断。
- 完整目录由已认证的 Playground include_unavailable 展示模式提供，不扩展 /v1 的默认客户端目录；public media catalog 的最低套餐证据有界缓存，仅补套餐标识，不能覆盖已认证账号的 available/reason。无效 payload 先纯校验，避免提前准备 ACP 项目。
- schema 43 幂等补 `credentials.quota_detail`，`Quota.detail` 附加匿名化套餐状态；只保存 tier/status/vip/expiry/probe 时间，不保存上游原始账户体。旧余额调用的 detail=None 保留已有信息，明确探测失败则写 unknown，成功余额不会因套餐接口失败丢失。
- Miora 订阅只作展示与目录失效依据，不授予模型权限；普通账号可使用无需 VIP 的模型并可能扣积分。账号和提供方目录签名包含稳定套餐字段与有效期边界，不含 probed_at，套餐变化或到期仅刷新受影响账号目录。二级分组勾选靠前，成员选择缩进并保持全页同一选择集合。
- 限额数字先检查有限性与 SQLite 整数范围；白名单类型严格 text/null，版本/策略/限额在同一数据库事务提交，失败回滚，坏 JSON 仅跳过无法解析的条目。
- 批量凭证支持 JSON 数组/JSONL/相邻对象、独立 Cookie 或完整 JWT/Bearer，邮箱前缀与上行邮箱只绑定明确的一条凭证，截断 JWT 不拼接跨账号票据。Miora 新账号昵称工厂按北京时间和新增无名账号序号惰性调用，旧账号重登不应用自动名；显式邮箱可改名。批量预览有视口限高且输入仍可手动编辑。

## 2apis v0.1.3：系统审查

- 华为云系到期时间必须先检查非有限值再转整数，缺失/非法到期元数据仍按未知处理；单条与批量导入共用同一归一规则。
- Retry-After 采用本地冷却作为下界，上界至少不短于本地策略，避免 24 小时提示上限截短已升到 32 小时或更久的冷却；未延长时不记录为采用上游提示。
- 设置数值按完整输入转换，整数必须处于 JS 精确整数范围；本地只存真正编辑过的草稿，后台刷新未编辑项不被旧缓存遮蔽。
- 更新操作跨页面完成后使状态缓存失效并重新取主机快照，不将旧操作响应写入后来挂载的页面。
- 更新助手的认证密钥使用 UTF-8 字节进行恒时比较，保持与启动时允许的字符串配置一致；错误密钥仍拒绝。
- 自定义统计范围无效时统一禁用聚合、延迟分位、失败归因和 CSV 导出，空范围不回落为全表查询。

## 2apis v0.1.2：Miora 认证审查

- 刷新响应的新 JWT 必须独立证明与已知账号 UID 一致；不使用旧记录 UID 或响应附加 UID 充当证明。身份不同或缺失时拒绝落库，提示重新登录，保留原 CID 和票据。
- 共享预刷新取得编辑锁后通过按 CID 的 O(1) 维护资格查询复核存在/硬禁用状态，避免并发终态认证失败后重复消费坏票。软暂停与普通冷却不阻止票据维护。
- JWT 元数据解析捕获过深 JSON，时间归一拒绝非有限值与超 SQLite 64 位范围的值并返回未知；各 claim 独立保留合法值，显式非法时间可回落有效 JWT。元数据不代替上游验签。
- Film Studio 账号 LRU 用使用者计数覆盖持锁、等锁和已唤醒但尚未恢复的调用；活跃账号不被淘汰，全部活跃可暂时超过容量，释放后回收。同账号目录与生成继续共用同一把锁。
- ACP 文本推理在取得账号锁后重新选择当前模型映射，避免目录更新/删除期间仍使用旧模型或 tier；未知模型不发推理。
- 前端 Miora 导入按精确 JWT issuer 识别 camelCase token JSON，接受原始 Bearer，手选渠道优先于嵌套导出 provider；默认模板随渠道切换，保留用户手写输入。

## 2apis v0.1.1：系统回归修复

- Miora 使用可信请求 CID 注入持久化票据读取器；Pacer 排队后、REST 发出前及账号锁取得后重读票据。账号身份变化或旧运行时项目变化拒绝混用，不扩大账号权限。
- 推理单独注入实时暂停检查，排队后暂停网关或账号停止推理；REST 额度/目录与 token 维护不使用该推理检查。
- 流式最终保护单独识别本地暂停与无效请求；未出帧时通知端点，首帧宽限内分别返回 503/400，已发头时返回同义标准错误帧，保持租约释放且不处罚健康账号。
- 运营暂停与本地请求拒绝分别记录 `service_paused` / `invalid_request`，前端显示“服务暂停” / “请求无效”，不计作渠道错误。
- 自动重新登录覆盖网络请求和落库全程持共享编辑锁，等锁后复核账号与凭证，取消屏蔽保护已经取得的登录结果提交。
- 媒体生成在等待和目录拉取后重新检查可用性；提交前取消删除未提交意图，进入生成 POST 后失败保留未知提交状态，禁止自动重放。显式尺寸/比例优先于模型衍生参数；ACP 取消作用域中仍限时释放连接。
- API Key 到期时间在写库前验证有限整数与 SQLite 64 位范围，非法输入返回 400；调度突发记录设置 90 秒 TTL、4096 项容量，保留当前请求的降速保护。
- 主机更新命令使用自动清理的私有 stdout 临时文件、丢弃 stderr，stdout 返回最多 1 MiB；超限与命令失败给固定错误，不回显环境和输出。保留 subprocess 超时杀进程与等待回收语义。
- 管理台敏感状态按当前会话用户名隔离；创建/复制/编辑 Key 和分组使用窗口代次防止迟到响应覆盖草稿。请求明细缓存以查看者身份和查询范围共同标识，SSE 关闭后忽略排队通知，筛选变更清空旧实时缓冲。

## 2apis v0.1.0：Miora 渠道

- 新增 `miora` 到现有 provider 注册表、统一模型解析、API Key 渠道绑定与公共凭证池；复用 OpenAI `/v1/chat/completions` 和 Anthropic `/v1/messages` 的协议转换，无新增 SQLite schema。
- 鉴权为网页 `authToken` JWT 和 `refreshToken`，JWT `sub` 归一为稳定账号身份。同账号重新导入就地更新，不同账号分别保存；凭证经现有 `APP_SECRET` 加密落库。唯一刷新写者为 `RefreshTask`，先持久化轮转票据；额度与聊天不消费长期刷新票据。
- 控制面 `/api/ai/workflow/create` → `/api/ai/cloud-agent/runtimes` → `/api/ai/cloud-agent/sessions`，推理通过上游签发的 CloudStudio ACP 链接。每账号复用专用项目、每请求新建独立会话；同账号整轮串行防止运行时 `tierKey` / `effort` 配置交叉覆盖，不同账号并行。ACP 先 GET 领取连接 ID，再 POST JSON-RPC；内容与控制结果可能分别在 GET / POST 流中，终态栅栏必须等两边完成。
- 模型清单从 ACP `session/load` 动态读取，网页 `/api/ai/public/cloud-agent/tiers` 补充计费倍率及三档模式。2026-11-25 实测 32 个真实目录条目 + 3 个模式。真实 `session/set_model` 负责选模，未知 ID 明确拒绝，不回落自动模型。
- token 预热分两层：模型目录启动/导入预热领取短运行时票，连接前重新获取短票；长登录票进入既有刷新窗口后由共享任务续期。仅尚未发推理的短票 401 可重建一次；流中断不自动重放已计费对话，并发送 `session/cancel`。
- 当前 ACP 没有可验证的 OpenAI 函数注册入口，采用严格 JSON 工具模拟；函数白名单及常见参数 schema 校验后输出中立 `TOOL_CALLS`，客户端函数由客户端执行并回传结果。Film Studio 图片/视频工具由网关独立执行，返回真实资源链接，云端文件执行事件不能冒充客户端工具。工具响应需要缓冲校验：`auto` / `none` 可返回正常完成的普通文本，但疑似畸形工具信封和无有效调用的 `required` / 指定工具响应仍按协议违规处理。ACP 如报告自动批准权限模式，推理前切回询问模式，并继续拒绝云端工具回调。ACP 请求截止时间跨拉帧 task 保持有效；兼容出口给 Miora 账号目录预检 35 秒总预算，超时报可重试的 503。
- ACP `max_tokens` 仅提示预算，不是硬上限；不支持的采样/结构化输出参数返回 400，非文本输入/输出在联网前拒绝。每轮推理档位明确设置，省略时使用本服务默认 `medium`；同账号跨项目别名共享锁。工具定义的常见 schema 格式在请求阶段校验，坏定义不会先产生上游推理费用。额度查询使用 `POST /api/miora-billing/credit` 的 `totalAmount - usedAmount`，未知/失败不伪造零余额。
- 本地抓包、真实会话票据和验证环境位于 `.local/`，该目录被 Git 忽略。公开代码与测试只使用合成凭证和注入网络边界。
- 部署验证补强：控制面 JSON 逻辑 HTTP 状态保留缺失运行时的 404 创建路径；Hy4 Flash 标准/免费路由使用独立目录键，原始 ID 不被合并重写；手工导入与刷新持相同编辑锁，服务启动先刷新再探测额度。ACP 建链纳入超时，POST 无结果断流可在 GET 已明确报告成功终态后恢复，错误终态及 RPC 错误仍失败，不重放推理。工具 JSON 禁止非有限数值，枚举按 JSON 类型比较。
- 流式拉取与关闭共享固定 Context，保留首帧预取、心跳和空闲超时的逐帧反压行为；正常结束与客户端取消均在原上下文关闭上游，避免跨 Task 恢复 ContextVar token 失败并妨碍租约回收。
- Miora 导入后的即时探测先通过 TaskRunner 调用共享 RefreshTask 按账号续期，等待完成并重读持久化票据后再探测；临时刷新失败不拿旧 401 判死账号。刷新获得编辑锁后重查是否仍需续期，防止并发导入/周期任务重复轮转同一账号。
- 软暂停仅停止 API 调度与推理探活；token 预刷新、额度探测、签到和成长维护继续。停机时先排空上游票据轮转与同锁落库，再关闭 provider/DB，防止一次性刷新票被消费但新票丢失。
- Miora 独立账号限速默认起点间隔 5 秒、在途 1、60 秒窗口；窗口次数现行默认 0（旧版本曾为 3），均可热更。窗口次数与并发独立，上游 429 使用账号 SOFT 冷却并保留 Retry-After，不重放已提交媒体或推理。
- API Key `credential_ids` 空数组表示全池，非空限定账号集合；schema 40 幂等迁移 JSON 列。目录、直连、回退和媒体均重新校验集合、渠道、Key/用户模型白名单；集合内在途优先与轮询，绑定坏数据拒绝鉴权，删除账号不会扩大权限。
- Film Studio 动态账号媒体目录与 ACP 文本目录合并，新增 `gateway_endpoints` 和 `output_modalities` 元数据。仅生图/视频 ID 不进入对话选择或推理探活；图像理解、3D 等官网能力说明与可调用端点分开标示。
- 标准 `/v1/images/generations` 与异步 `/v1/videos` 使用现有 Key/用户准入和账号护栏。任务与文件私有持久化，视频后续查询仅恢复同一任务；下载固定官方 HTTPS CDN、禁止重定向、限制总字节，不携带上游令牌。HMAC 短期资源地址绑定任务，获取时复核 Key/用户权限。
- Miora 对话自动媒体在现有账号节流租约内执行，复核日限额、动态账号目录和实时权限，保留客户端函数。Responses `image_generation` 声明只提供工具，显式 tool_choice 才强制生成；返回文本资源链接。生成提交不重试，未获真实 token/credit 用量时保留未知值。
- 程序不再种入 Zen/Kilo 默认账号；手工添加和删除重启保持用户选择。添加凭证流程整合登录链接补丁的复制、刷新、回调确认与串行轮询；请求明细排在压缩收益前。
- schema 41 增加 `api_keys.key_enc`：新 Key 加密保存，重新查看要求本人有效会话、CSRF、当前密码、并发验证限制与会话 epoch 复核；响应 no-store，审计无秘密。旧摘要不可逆，不自动轮换现有 Key。
- schema 42 增加正式渠道分组/成员表和 `api_keys.group_ids` 幂等列；组身份稳定、同渠道成员、版本冲突 409。按组与按账号互斥，动态 union 在每个 Key 请求解析，空集合/缺组拒绝不扩池。辅助 search/fetch 同样收窄；轮换记录按鉴权 Key/CID 分开且 LRU 有界，健康/冷却/在途共享。
- 小内存部署：全响应生命周期的活跃和输入预算、读体前 FIFO 队列、有界等待；媒体按块 Base64、共享 IO 名额、拒绝 CDN 压缩流；ASGI 头部/正文取消均保证释放工作和额度。大 ACP 缓冲收紧，热账号目录128、闲置限流缓存清理；日志200待投递、一次唤醒、线性敏感标识符扫描，保持完整脱敏和持久写入。
- 主机更新构建改为固定 digest 的专属 docker-container BuildKit，核实256MiB/512MiB总量/CPU25%，禁止退回不受限构建。构建器结束停止保留缓存，主机Docker配置放在受保护state目录，避免ProtectHome下初始化失败。
- `/v1/user/balance` 仅汇总 Principal 的当前渠道和账号范围，分组动态解析同样生效，不泄露其他账号额度。
- 媒体模型的目录参数校验错误在生成 POST 前返回 400 并清除未提交意图；已发送 POST 的失败仍持久保留，不自动重放。
- 可明确归属 Miora 的聊天请求在配额准入、账号排队与非流式保活前复用 ACP 参数/消息/工具校验，返回 400；可信目录也会提前拒绝未知模型。缺失目录和混合渠道请求保留原路由行为，已经开始的真实上游失败继续使用保活错误正文。 Miora 冷目录最多并发加载 8 个账号，每个账号目录加载最多 20 秒；超时按 15 秒短间隔重试，不延长同版本旧目录的新鲜期。继续按账号和权限版本隔离缓存；公开列表及单模型目录最多等待 35 秒。云端工具拦截后不再自动重开推理，不执行或转发任何云端工具。
- 更新回滚先校验旧备份；仅在字面量 APP_SECRET 一致、同 CID/provider、票据密文变化且已知有效时间单调更新时事务保留四项登录列。坏库、缺列、密钥不符或回填失败记录受控警告并恢复旧库，不保留新 Key/分组/schema，不修改原备份。

> 结论：九个上游厂商、十个渠道（CodeBuddy 国内 / 国际、TRAE SOLO、OpenCode Zen、Kilo、Qoder、CodeArts、OfficeAce、小浣熊、灵犀）统一为一条 OpenAI 兼容出口，公共凭证池 + 统一模型名 + 自动调度 + 按人用量统计；实现见 [TECHNICAL.md](TECHNICAL.md)，使用与部署见 [README.md](README.md)。

本文只记仍成立的目标、上游事实、架构与约束。

## 1. 目标与非目标

**目标**：单一 OpenAI 兼容出口挂十个渠道；`模型@渠道` 精确指定；凭证 admin 集中维护、全员共享；调度器自动挑健康号，上游死亡自动冷却；按人统计用量与估算成本。

**非目标（硬边界）**：

- 不做按 token 的计量计费——上游订阅制，成本不随 token 线性增长；Key / 用户级配额只是可选旁路治理，默认全关、判定异常放行，**不是安全边界**。
- 不做通用 provider 网关——硬编码十渠道 + 一个可选的通用标准端点渠道 `generic`（部署者填 base_url）。
- 不做**上游积分 → 货币**换算——各渠道积分互不通用，分开记流水；成本只按刊例价估算，USD 落库并按可配汇率另记 CNY 展示值。
- 仅支持受限主机助手的一键更新和幂等 SQLite schema 升级，不做任意远程命令执行或 mTLS；端口的 IP 限制交给反向代理。

## 2. 上游事实与协议要点

| 渠道 | 协议 / 鉴权 | 关键约束 |
|---|---|---|
| `codebuddy` | `POST /v2/chat/completions`，**仅流式**；设备码认证 | `11140` 账号级风控（换号/重登无效）；`6004` / `14003` 模型级；`11102` / `11158` 负缓存；`11129` schema 拒收；`11115` 上下文超限；`11134` 供应商过载 → QUEUE；`14018` / `1005` 额度耗尽 |
| `codebuddy_intl` | 同协议、独立账号体系 | 首条必须 system（否则 `400/11128`）；指纹对齐官方 CLI 2.185.0 |
| `trae` | `POST /api/agent/v3/llm_utils_chat`，仅流式 | 签到须回查积分到账；`1005` / `4008` → CREDIT；`4001` 参数 / 模型不可用；两键 `max_tokens` 都不生效 |
| `qoder` | 私有 COSY 签名 + 信封 SSE | 保活帧 `body:"null"` 必须跳过；节点故障包成 400 → MODEL；401 一律 DEAD、403 多数 SOFT |
| `codearts` | `SDK-HMAC-SHA256` + DPoP | refresh_token 一次性且与 `client_id` + 私钥绑定；并发 3 会话（`TM.00001041`）；`001001020` 非多模态 → CAPABILITY；额度＝积分 |
| `officeace` | 聊天 Basic 不过期 / 控制面 V11+SDK 双签名约 2h | 限流走伪 200；`81004` / `81009` 模型级；`max_tokens` 需改写 |
| `raccoon` | 标准 OpenAI + 网页会话 JWT | 未知模型静默回落默认 → 双层校验；`429 user_model_rate_limited` → CONCURRENCY；缺 `x-client-device-id` 回 `100002 params_invalid_error`、会话不可信回 `400 200811 device_bind_required` |
| `lingxi` | WPS `wps_sid` cookie，一次对话三条请求 | 按 run 计费 → 缓存 1h；`usage.total_tokens` 是上下文大小需自算 |
| `zen` / `kilo` | 标准 OpenAI，虚拟凭证 | zen 需门禁伪装（UA / session / tools），充值后可落 Console API Key 切付费档（单槽覆盖）；kilo 有 `isFree` 无需探活 |
| `generic` | 标准 OpenAI，部署者自己的 key | 401/403 → `DEAD`（与 zen / kilo 相反） |

小浣熊兼容 xiaohuanxiong2api 单账号 JSON、Cookie、`Copy as cURL` 与账号文件批量导入；前端单条与批量导入均提供 F12 一键提取脚本，导入后缺昵称时按「手机号优先、兜底 UID」自动命名，并在首次导入时自动幂等领取桌面端 + 移动端新人积分（各 +3000），账号行内三点菜单提供「新人三端积分」二级/三级子菜单与分端状态弹窗。由于实测上游 `/api/web/auth/v1/refresh` 不会延长 30 天 `exp`，小浣熊续签改由管理台「重新提取 Key → 桌面授权换码（可复制链接进无痕窗口授权后粘贴 `authorization_code` / 回调串）」与「小浣熊账号」独立配置分组下的可选外部续签服务协议（`raccoon_renew_endpoint` + 提前窗口 `raccoon_refresh_skew_hours`）协同承担，未启用自动续签的纯 Token 账号诚实标为不可自动续签以激活临期优先调度。只对 `session_without_bound_device` 且上游明确允许首次绑定的会话补绑定；不重绑会话不匹配的设备，签到以当天发放流水确认为准。小浣熊目录的连字符版本号异名（含 `glm-5-4`、`kimi-k3-1-pro`、`deepseek-v4-1-flash-1017/1214`、`sensenova-6-8/6-9-flash`）合并到规范 ID，目录同步解析 `params.context_window` / `params.max_tokens`，在 Playground 按渠道筛选选中后可锁定路由，转发仍使用真实目录的原始 ID。

**跨渠道事实**：

- **reasoning 客户端给什么透传什么**；`reasoning_effort` 缺失补 `medium`（不发则 CB 把思考写进 `delta.content`）。三项可选机制（`REASONING_EFFORT_MAP` / `ANTHROPIC_THINKING_EFFORTS` / `FORCE_DISABLE_THINKING`）默认全关，全关行为逐字节不变。
- **输出上限键名不对称**：CB 只认 `max_tokens`、TRAE 两键都不生效——不做键映射。
- **图片能力标志不可信**：入站统一归一 `image_url`，**不做模型能力门禁**，能否识图交上游裁决。
- **登录三轨**：`poll`（CB / Qoder / OfficeAce）、`callback`（TRAE 302 回 `/authorize`）、`paste`（CodeArts 本机回环监听不到）。同一账号重登按稳定身份**就地合并**，不新增重复行（重复行会绕过节流与统计口径）。
- **积分语义不同**：CB 有周期重置，TRAE / CodeArts / 灵犀各自权益包独立到期 → 健康分统一百分比，到期阶梯按渠道落库。

## 3. 架构决策

### 3.1 三平面单进程

一个 FastAPI 进程内三平面，共享同一份 SQLite（WAL + `busy_timeout=5000`）与 Provider 客户端：

- **请求面**（API Key 鉴权）：`/v1/chat/completions` · `/v1/responses` · `/v1/messages` · `/v1/models` · `/v1/user/balance` → 协议层 → 执行引擎 → 中立事件流 → 十渠道 Provider。
- **管理面**（会话 Cookie + RBAC）：React 管理台 → `/api/*`。
- **后台面**（无 HTTP 入口，`TaskRunner` 起 12 类循环）：额度探测、token 预刷新、签到、成长、活跃上报、明细清理、备份、模型列表兜底刷新、模型探活、OpenRouter 目录刷新、运维告警、上游状态聚合。

**为什么这样切**：请求面无状态、可并发，不知「人」是谁（只认 Key 归属用户）；两鉴权面互不替代（Key 进不了管理台，Cookie 进不了 `/v1`）；后台面与请求面共用 Provider 与节流器——风控按最小间隔生效，不能各发各的；三面共享一份 SQLite，升级只重启一个进程。

### 3.2 Provider 边界与会话粘性

Provider 只管上游私有部分（发请求、解析事件、分类错误、凭证生命周期、额度探测）；调度、冷却、重试、统计全在共享引擎。接口三类：凭证生命周期、`probe_quota`、执行与分类。

**会话粘性三级**：body 显式键（`conversation_id` / `prompt_cache_key`）> 请求头（`x-session-id` 族，须匹配 `[A-Za-z0-9._:-]{1,128}`）> 消息增量前缀指纹。头夹中间：body 最精确，头比指纹可靠；头值掺 `username` 再哈希，否则可猜头值占用别人账号；带 `user_id` 时不派生前缀兜底键（同用户并行对话前缀可能相同）。**请求级错误（`REQUEST` / `CONTEXT` / `NETWORK`）换号后不重绑**——上游前缀缓存按账号隔离，误重绑会让命中率从 97–99% 掉到 0–12%。

### 3.3 调度与冷却

选号顺序：**手动 pin**（绝对过滤，不是同档提权）→ **免费优先**（`credit_rate == 0`，`None` 不算免费；x0 会被实测扣费校准）→ **在途最少**（并发拆分，静态指标会全压同一个号）→ **到期额度两级**（36h 主窗口，7 天次窗口）→ **健康度三态**（`known > unknown > exhausted`，探测失败算 0 分会让其永远轮不到）→ `credential_id` 稳定。

**冷却必须分两层**：`429 + 6004` 是「此模型在当前账号用超」，`400/404 + 11102` 是「当前账号没此模型」；一律记账号级 → 一次模型级限流踢掉整号。故账号级写 `cooling_until`（带来源 `cooling_kind`，`revive` 默认保留上游点名的限流 / 额度类），模型级另建 `credential_model_cooldowns`；账号级冷却出现时清该凭证模型级条目，防「切模型」绕过。

时长：`PLAN` 12h、`SOFT` 60s、`OTHER` 连续 3 次→10m、`MODEL` 10m 起翻倍封顶 2h、`BLOCKED` 6h 起封顶 24h、`CONCURRENCY` 首枪 60s 且同一命中链才翻倍（封顶默认 5min / raccoon 30min）、`CREDIT` 到次日 04:00、`RESTRICTED` 2h 起按命中次数翻倍（封顶 7 天；同渠道窗口内第二个不同凭证再中招 → 该渠道整体 24h）。**上游点名的恢复时刻优先于常量**：`Retry-After` 或正文 `reset at … UTC+8` 解析后钳在 `[now + 常量, now + 24h]`；CB `429+6004` 头缺失时只能读正文。

**传输层失败归 SOFT**：`httpx.TransportError`、`ssl.SSLError`、`UpstreamTransportError` 统一在 `executor._classify` 兜住；不泛化到 `OSError`，`ssl.SSLError` 必须单列（否则逃成 `internal_error`：不换号、不冷却、统计零痕迹）。

**「窗口内积分总量」而非单一到期日**：CB 额度是几十个各自到期的小包，只存一个日期没有区分度；落库到期阶梯 `[(到期 epoch, 包剩余积分)]`，过滤 `end > now` 且排除已用完，两级窗口才够区分。展示用 `quota_packages` 与调度用 `quota_expiry_ladder` 分开存。

### 3.4 模型名与出口

三字段派生：**原代号**（`raw_id`，转发时经别名表换回，永不改动）、**归一键**（合并键 / 对外 id）、**展示名**。`/v1/models` 的 `id` 一律归一键，原代号进 `by_provider.{渠道}.raw_id`；同模型异名由 `MODEL_SYNONYMS` 收敛，只登记人工核实；哨兵名（`auto` / `default`）不跨渠道合并。

中性事件层（`EventKind`：`content` / `reasoning` / `tool_calls` / `usage` / `finish` / `error`）之上挂三个出口适配器：OpenAI chat、Responses（Codex CLI）、Anthropic Messages（Claude Code）。**入口语义收口**：`response_format` 只放行 `text` / `json_object` / `json_schema`；Anthropic `cache_control` 默认原样透传，只校验结构，无标记时映射逐字节不变。

### 3.5 数据落库边界

- **落库**：调度状态、到期阶梯、签到审计（`checkin_events`）、竞态敏感的凭证状态。重启不丢。
- **进程内**：签到去重、模型列表缓存、任务运行态、迟滞计数——重启归零，**不编造记录**。去重是运行态，与审计日志是两回事。
- **文件**：模型目录 `DATA_DIR/model_catalog.json` 与 `openrouter_catalog.json`（默认 `DATA_DIR=./data`）。
- **脱敏纪律**：不存提示词、回答、请求头、Token、工具参数、原始错误体、会话 ID。唯一例外 `DUMP_REQUEST_BODIES=true`（默认关，有界保留 200 份，不得长期开启）。
- **schema 变更纪律**：`schema.sql` 只加不改；新增列走幂等补列，删表须同时补删表迁移并升版本（`CREATE TABLE IF NOT EXISTS` 对老库无效，不补删则遗留死表）。

### 3.6 观测与告警口径

- **失败归因按尝试计**：硬失败每次尝试一行，限流 / 额度 / 超时 / 上下文等每次请求一行且类型取最后一次错误的真实归因；`failures − rescued` 是未被救回的失败尝试数。
- **九类告警**：池耗尽、任务连续失败、token 到期、上游错误率、单 Key 用量暴涨、非工作时段请求、预算分层、渠道零成功、签到连续失败。`channel_dead` 不会被 fallback 稀释；`checkin_failing` 只计最近一次成功后的连续业务失败。签到告警按凭证、北京时间自然日去重，即使当日恢复并再次失败、或服务重启也不重复新增告警；已触发告警仍可正常恢复。Token 到期默认提前 1 小时提醒；未恢复告警按凭证与实际到期时间去重，同一次到期跨静默窗/重启不重发，不同到期可重新告警，续签退出窗口保留恢复通知。签到成功不保证延寿，不作为到期告警的抑制条件。
- **上游状态聚合只做解释不做决策**，不进选号与熔断；只存内存不落盘（重启后拿几小时前的「一切正常」比「尚未抓取」更危险）。


## 4. 关键取舍与否决理由

| 决策 | 否决的替代 | 理由 |
|---|---|---|
| 同步 sqlite3 + 手写 SQL | aiosqlite / ORM | 本地微秒级操作，asyncio 封装与 ORM 开销大于收益（十几张表规模） |
| 单进程三平面共享一份 SQLite | 管理面独立服务 | 两面共用执行引擎与仓储；升级只重启一个进程 |
| 双 httpx 客户端 | 单客户端通吃 | 聊天流需 `read=None` 防长流截断，短请求需总超时防悬挂 |
| 账号级 + 模型级两层冷却 | 只记账号级 | 一次模型级限流会踢掉整号 |
| `codebuddy_intl` 独立渠道 | 切 `CODEBUDDY_API_ENDPOINT` | endpoint 是进程级单值，切过去会让存量国内凭证打到国际站（两站账号与额度不通用） |
| Zen / Kilo 用虚拟凭证行 | 每环节加「无凭证 provider」分支 | 调度 / 冷却 / 统计 / 粘性全按 `credentials` 行工作，种一条空凭证代价更小 |
| Zen 注入 `bash` / `read` | 直接报错要求客户端带工具 | 「对上游撒谎、对客户端诚实」：只补缺，有同义工具就改写透传，没有才过滤并收敛 `finish_reason` |
| 三轨 OAuth，`/authorize` 靠会话 + `loginTraceID` 双绑定 | 只靠 Origin / Referer 判同源 | 回调本就跨源 302，`no-referrer` 可绕过 |
| effort 映射默认不做，只 `setdefault` 补 `medium` | 内置渠道默认矩阵 | 未实测即编造；改为默认关闭的三项机制 |
| 批量运维复用单条动作；`delete` 带独立二次确认 | 批量 `refresh` | `refresh` 强刷白耗一次性票据。批量 `toggle` 传显式 `enabled`；删除逐条反馈并保留失败项选择 |
| 统计以 `usage_hourly` 为准 | 全部读明细 | 小时汇总永久、明细 90 天；代价是最近 ≤5 分钟未汇总不计入 |
| 成本估算为下限 | 拿 0 冒充免费 / 猜价 | 匹配不到价表或未上报输入 token 就不计，`null` 显示 `—` |
| 批量审计只记一条汇总 | 逐条审计 | 50 个号是一次操作、一个意图 |
| 窄屏表格卡片化改样式不改 DOM | 按视口渲染两套 JSX | 页面测试按 testid 断言，DOM 一变换语义就没了 |
| 凭证页一个渠道一个组，后端不拆行 | 每条 token 一行 | `refresh_token` 一次性且绑定 `client_id` + DPoP 私钥，拆行会二次刷新并烧票 |
| 内置检索工具独立出口 | 只在 Responses 里映射 `web_search` | 先有可直连的出口，再谈把托管工具映射过来（未做） |

## 5. 安全边界（审查结论）

| 面 | 结论 |
|---|---|
| 上游端点 | 各渠道独立 `*_ALLOWED_ENDPOINTS`；CB 国际白名单**刻意不含国内站**（只校验「在名单里」不够，Token 会照样跨站发）；TRAE `apiHost` 用户可控 → 导入按白名单拒；`generic` 非回环强制 https（明文 http 只允许回环，防 API key 在链路上裸奔）；officeAce `model_base_url` **出口按 DNS 复核**（每个解析结果过 SSRF 黑名单，解析失败按阻断）——它带的是不过期的 Basic 凭证 |
| 凭证加密 | Fernet + `APP_SECRET`（**建议 ≥32 字符随机串**，低于 16 或低熵/已知占位值拒启动）；**丢失 = 凭证全部不可解**，不做轮换；解密失败给可行动错误码，批处理路径跳过该凭证 |
| API Key | 仅存摘要，明文只回显一次；可限渠道 / IP（默认不信 `X-Forwarded-For`，仅 `TRUST_PROXY=true` 取最后一个，且 `TRUSTED_PROXIES` 非空时只对名单内对端解析）/ 模型（无法判定时 fail closed）/ 到期；发删与导出都进审计；`daily_cost_usd` 在存在无价请求时 fail closed（量不出成本就不声称有配额） |
| 用户级策略 | 会话 Cookie 只回答「你是谁」，Playground 是免 Key 直连 → 模型白名单与配额必须落在人身上，否则 viewer 用 Cookie 就能绕过 Key 的限制；Playground 的模型列表也按用户白名单裁剪（列表侧不能比调用侧更宽） |
| kill switch | 拦在鉴权依赖而非各端点（新端点不会漏拦）；管理台与登录保持可用（否则开了就关不上） |
| 会话 | `SameSite=Lax` + 写操作 CSRF；`Secure` 按实际协议（登出删除 Cookie 同属性）；无 Cookie 的写端点也做跨站防护；吊销用 `session_epoch` 自增而非会话表，**登出也 bump**（被窃 Cookie 立即失效，不必等 12h 过期） |
| 登录限流 | IP / 用户名两级固定窗口 + PBKDF2 并发上限；**回环只在没有 `X-Forwarded-For` 时豁免**（反代回源的对端恒为 127.0.0.1，无条件豁免会让 IP 维度全废） |
| 错误与日志 | 错误响应不回流上游正文；未匹配 `/api`、`/v1` 返回 JSON 404（任何方法）；`ClientDisconnect` → 499；日志页 `redact_or_drop` 整行过滤，宁可漏一条也不把凭证推进浏览器；日志落库走**有界队列 + 后台线程**（队列满即丢，绝不在事件循环上抢写锁） |
| 输入 | 请求体上限（登录 8KB / 备份恢复 512MB / 其余 16MB）；备份上传**流式落盘**（不把 512MB 读进内存）；拒绝越界数值与 `NaN` / `Infinity`（含 `1e999`）；SSE 单行 / 单帧缓冲有界；非 2xx 错误体与短接口成功体都有界读取 |
| 观测出口 | `/metrics` 在 `METRICS_TOKEN` 留空时**只放行回环对端**；公网入口模板（Caddy / nginx）另已摘除该路径 |
| 热更 | 写入即校验（float 拒 NaN/±inf、长度上限）；webhook 只接受 `http(s)` 且做 SSRF 校验（写入期 + 投递前按 DNS 复核） |

**明确不做**：mTLS；管理台与端口的 IP 限制（交给反向代理）；全量请求审计。

## 6. 风险清单

| 风险 | 等级 | 对策 |
|---|---|---|
| CB 协议复杂度高 | 高 | 先 bearer-only 跑通再补 OAuth；不可逆动作用配置开关总控 |
| 上游 SSE / 私有协议变更 | 中 | 样本存 fixture 做契约测试；解析失败不静默（`UpstreamProtocolViolation`） |
| 模型 ID 撞车导致路由错误 | 中 | 扁平名 + 归一键合并 + 健康度路由 + `@渠道`；统计行强制带 provider |
| 未知模型静默回落 | 中 | 发请求前按目录校验 + 流首帧比对回显 `model`（raccoon 实测会回 200 + 默认模型） |
| 上游 credit 不保证可得 | 低 | credit 仅辅助展示；健康度只依赖额度探测接口 |

## 7. 路线图未完成项

- **`generic` 多渠道**：一个部署只配一条（渠道 id 固定 `generic`）；多接几家需把 `KNOWN_PROVIDERS` 动态化，未做。
- **Zen 客户端档位**：`ZEN_CLIENT_PROFILE=v2`（复刻官方 2.x 指纹）已实现但默认不切——2026-11-19 上游免费额度耗尽，两档均无法端到端复验，待额度恢复后 A/B。
- **Responses / Anthropic 出口验证**：仅按官方 SDK 做契约验证，**未经真实 Codex CLI 端到端**。
- **`cache_control` 透传实测覆盖**：6 家已验证；zen 因 `FreeTierError` 不能验证、OfficeAce 未跑探针，小浣熊与灵犀未验证。
- **内置检索工具**：国际站是否同样挂载 `/agenttool/*`、搜索 / 抓取是否消耗积分，均未核实；Responses 的 `web_search` 托管工具仍未映射过来。
- **告警「多 IP 同 Key」**：不存 IP，故该规则未实现。
- **CodeArts 签到之外的活动操作**：未接入。
- **上游状态聚合**：只做解释不做决策，不进选号 / 熔断（不是缺陷，是边界）。

## 系统更新事务

管理台「更新系统」经管理员/CSRF 端点调用独立 root 主机助手的固定动作。
合法 GitHub owner/repo 的 main 完整提交 SHA 为更新目标；版本与 commit 共同显示，
同版本不同提交可检测。ci.yml 最新运行全部成功且 backend/frontend/compose/security/platform
均成功才允许构建与切换，force 只允许覆盖已备份的本地源码，不绕 CI。
旧服务在构建期间运行，切换前排空并备份校验源码、完整 data、SQLite、密钥和部署配置。
切换失败恢复旧镜像、代码、数据库、权限与配置并验证 healthy；主机持久化进度、锁与重启恢复。
APP_SECRET、账号、API Key 与 Tunnel 配置保留，应用不持有 Docker socket。
助手 unit 保留运行目录跨停止/重启的 inode（`RuntimeDirectoryPreserve=yes`），
仅重新创建目录内的 socket，保证应用现有目录挂载仍能连接；旧失联挂载需重建应用恢复。
接口与安装细节见 [scripts/SYSTEM_UPDATE.md](scripts/SYSTEM_UPDATE.md)。

### v0.1.84 小浣熊排队与 Miora 流式拒绝处理

- 小浣熊默认单账号并发 2，启动间隔至少 5 秒，滚动 60 秒最多启动 6 次。已有环境变量和面板覆盖值优先。小浣熊专属账号队列和直接调用各自等待上限为 30 秒，已有更短的准入超时仍生效。排队超时不触发上游账号冷却。
- Miora 专属流式请求在首帧前最多保留 30 秒响应头判断时间，避免默认 5 秒宽限或 15 秒心跳提前提交 HTTP 200。明确拒绝在此期间返回 HTTP 400 和 upstream_refusal，出帧后仍按流内错误处理。代理和客户端读取超时需大于 30 秒。保留首字与速度统计，不重试明确拒绝。
- 上述调整不保证消除上游 200109 或 refusal。上线后分别观察受限比例、排队超时、首字延迟及拒绝比例。

### v0.1.85 小浣熊账号临时隔离与出口诊断

- 小浣熊聊天 HTTP 403 或 SSE 错误帧中明确的 200114 仍终止当前请求，不跨账号重放。账号按 5、10、20、30 分钟递增隔离，较长的有效 Retry-After 仍生效。隔离期间的迟到响应不重复升级，原有长冷却不缩短。到期后用下一次正常请求验证，成功后清零。手动停用账号不会自动启用。
- 凭证面板从本版开始记录最近成功对话、最近出口拦截和 200114 轮次。连续 3 轮提示检查权限。带 x-tt-system-error 的边缘拦截单列 upstream_edge_blocked，不累计账号失败。普通 429 支持 resetAt / reset_at 秒或毫秒时间戳，沿用上游提示和本地退避下限。保留 200108、200109 策略。
- SQLite v54 增加三列。升级前备份，回退旧版时需同步恢复升级前的数据库。默认并发 2、启动间隔 5 秒、每分钟 6 次保持不变。


## v0.1.90：Miora 零输出拒答单次恢复、白名单 _meta 诊断与紧凑 JSON 序列化

- Plan A 新增 `miora_refusal_retry_enabled`，默认 `False`。启用后只对零输出、零回调的 Miora `refusal` 做一次静默恢复，优先另一健康 Miora 凭证，再回退同凭证新 ACP session；重试前先执行额度探测，拒答不触发冷却、不跨提供商回退，恢复窗口封顶 45 秒。
- Plan B 严格使用 `_ACP_META_KEYS` 白名单记录 `_meta` 诊断，并扩展 `metaReason` 候选。诊断只保留允许的键名和安全原因，不泄露原始值或未知键。
- Plan C 为 handoff contract、caller names 与 Conversation JSON 使用无损紧凑 JSON 序列化，保持字段和值不变。
