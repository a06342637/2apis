export type ReleaseNote = {
  version: string;
  published?: boolean;
  title: string;
  categories: readonly string[];
  changes: readonly string[];
};

// Add one entry for every Neon2API release. Grouping and ordering are derived from the version.
export const RELEASE_NOTES: readonly ReleaseNote[] = [
  {
    version: "0.1.91", title: "Miora CodeBuddy _meta 拒答诊断与 cloud-tool 日志一致性",
    categories: ["Miora", "诊断", "协议兼容"],
    changes: [
      "ACP 诊断严格记录 CodeBuddy/Miora _meta 的安全顶层与嵌套键，识别 finish reason，并在拒答时保留脱敏的 late RPC 观测。",
      "云端工具拦截的 canonical 运维日志前缀为 Miora ACP turn blocked: upstream_tool_blocked。",
    ],
  },
  {
    version: "0.1.90", title: "Miora 零输出拒答单次恢复、白名单 _meta 诊断与紧凑 JSON 序列化",
    categories: ["Miora", "拒答恢复", "诊断", "协议兼容"],
    changes: [
      "新增 miora_refusal_retry_enabled，默认关闭。启用后只对零输出零回调 refusal 做一次静默恢复，优先另一健康 Miora 凭证，再尝试同凭证新 ACP session；额度探测优先，45 秒封顶，不冷却、不跨渠道。",
      "ACP 诊断严格按 _ACP_META_KEYS 白名单记录顶层键名，扩展 metaReason 候选，不泄露原始值或未知键。",
      "handoff contract、caller names 与 Conversation JSON 使用无损紧凑 JSON 序列化，字段和值保持不变。",
    ],
  },
  {
    version: "0.1.89", title: "Miora 免审内置工具防护与旧思考精简",
    categories: ["Miora", "工具桥接", "诊断"],
    changes: [
      "Prompt 显式封禁 Miora 免审内置云端工具（ToolSearch、DeferExecuteTool、Fetch/WebFetch、WebSearch、Agent、Skill 等），并在携带客户端工具发往 ACP 时仅剥离早于最后一条 user 的旧轮次 assistant.reasoning_content，保留无工具纯对话、当轮思考与全部客户端工具定义。",
      "诊断新增 fetch 类型、白名单内置工具标签与 invalid_native_start 子因；仅同回合容忍零数据泄漏的 ToolSearch、DeferExecuteTool 失败回执与 WebFetch 安全中心策略拦截，回合结束仍强制校验合法客户端 JSON 提案。",
      "公网 Fetch/Agent/WebSearch 与 execute/edit 继续严格拦截；未出可见帧、无权限回调且本轮无写/执行接触时，仅对已知非写内置工具拦截共享 cap=1 预算静默纠偏重试 1 次。",
    ],
  },
  {
    version: "0.1.88", title: "Miora 普通答复兼容与超时归因修复",
    categories: ["Miora", "兼容性", "统计"],
    changes: [
      "工具可选时，普通 JSON 标量答复保留原文，不再误报工具格式错误或追加纠正请求。必选函数和参数校验继续生效。",
      "上游首事件超时等失败耗尽准入期限后保留真实错误及凭证，避免被后续账号排队超时覆盖。",
      "保留插件、原生权限和明确拒绝保护。Miora 内部模型网关 HTTP 500 的具体原因仍待确认。",
    ],
  },
  {
    version: "0.1.87", title: "Miora ACP 来源识别与限时诊断",
    categories: ["Miora", "诊断"],
    changes: [
      "区分 GET 和 POST 通道。开启诊断后，明确拒绝时最多再观察 250 毫秒，记录同一 RPC 的迟到结果，不自动重放。",
      "诊断默认关闭，需指定单个 Key 和 24 小时内的截止时间。日志仅记录脱敏信息，上游拒绝的具体原因仍待确认。",
    ],
  },
  {
    version: "0.1.86", title: "Miora 可空输出预算回退与 ACP 脱敏诊断",
    categories: ["Miora", "兼容性", "诊断"],
    changes: [
      "非空 max_completion_tokens 优先，否则回退 max_tokens；两者均为空或缺失时不生成预算提示，显式零值仍拒绝。保留消息次数和顺序，输出预算不保证硬截断。",
      "默认关闭、按单 Key 启用的请求结构与 ACP 终态诊断，仅记录脱敏后的结构、阶段和固定错误分类，不记录消息正文、工具定义或凭据。",
      "明确拒绝仍终止本轮、不自动重放；新增诊断不改变响应、异常、取消或重试行为，不宣称已解决首次拒绝。",
    ],
  },
  {
    version: "0.1.85", title: "小浣熊账号临时隔离与出口诊断",
    categories: ["小浣熊", "稳定性", "诊断"],
    changes: [
      "200114 触发账号隔离，连续拒绝按 5、10、20、30 分钟退避。当前请求不重放，到期后仅放行一次恢复验证。",
      "区分出口拦截与模型服务受限，面板显示隔离轮次、预计解冻和最近成功。普通限流识别秒和毫秒恢复时间。",
    ],
  },
  {
    version: "0.1.84", title: "小浣熊排队上限与 Miora 流式拒绝处理",
    categories: ["小浣熊", "Miora", "稳定性"],
    changes: [
      "小浣熊单账号默认并发 2，启动间隔 5 秒，每 60 秒最多启动 6 次。专属请求本地排队上限 30 秒。",
      "Miora 专属流式请求在首帧前最多等待 30 秒再发送响应头，期间明确拒绝返回 HTTP 400。正常内容到达后立即发送。",
    ],
  },
  {
    version: "0.1.83", title: "Miora 嵌套工具参数对象兼容",
    categories: ["Miora", "工具兼容", "安全边界"],
    changes: [
      "文本工具提案的嵌套 function.arguments 对象与 JSON 字符串统一走既有函数白名单、参数 schema、choice 和并行校验；客户端出站仍为 JSON 字符串。",
      "增加等价参数与 53 工具首轮交接回归；保留原生工具、权限与 refusal 保护，不接收未知函数或非法参数，不宣称上游拒绝全部恢复。",
    ],
  },
  {
    version: "0.1.82", title: "小浣熊启动节流、冷却合并与 Miora 有界恢复",
    categories: ["小浣熊", "Miora", "稳定性", "诊断"],
    changes: [
      "账号与模型冷却保留最大截止；活跃限制不被迟到短错误或成功收尾清弱，同轮并发限流不重复升级。",
      "小浣熊复用真实 UID 单次准入，严格检查每次启动间隔，新增可热更滑动窗口；保留直接 SSE、代理、签到、三端积分和续签。",
      "Miora 精确 pre-prompt effort 失败在单次重新校验后启用 5 分钟本地隔离，不续长期限、不删 runtime、不降 effort；工具格式与合法恢复共享最多一次额外推理，native 权限拒绝不重放。",
      "新增零内容结构与阶段时间诊断，首事件不冒称首正文、缺 usage 不伪造 token/s；明确 refusal 与访问拒绝仍终止，不宣称官方故障全部恢复。",
    ],
  },
  {
    version: "0.1.81", title: "Miora 运行时配置修复与小浣熊原版调用核心保留",
    categories: ["Miora", "小浣熊", "稳定性", "代理"],
    changes: [
      "Miora 同真实身份／runtime 的项目别名失效旧档位确认，tier 更新后重确认请求 effort；配置成功后再创建本轮 session，减少准备失败的无用会话，不静默降档。",
      "明确 pre-prompt effort 失败按真实嵌套结构纳入原有一次重新校验，初次与纠正共享 caller 工具契约；保留 refusal 终止、函数白名单、schema 与云端工具安全，不承诺上游持续故障已消失。",
      "参考原版 Coding2API 的直接 SSE、稳定设备头与 UID 并发保护，保留代理、签到、三端新人积分、F12 导入、桌面授权换码和双轨续签；不在聊天前置签到或登录。",
      "绑定聊天的小浣熊冷目录使用 4 个有界工作协程及共享目录槽；SSH 解析只读快照，完整相同代理配置保存不重启隧道，显式 SSH 失活不静默直连。未用保活或并发吞吐冒充单流 token/s 提升。",
    ],
  },
  {
    version: "0.1.80", title: "真实账号并发协调、思考档位与筛选批量分组",
    categories: ["并发", "调度", "分组", "稳定性"],
    changes: [
      "Miora／小浣熊按真实账号身份共享执行名额，重复凭证、不同 Key 和项目别名不重复计容量；保持 Key 渠道／分组边界。",
      "账号暂忙使用有界公平等待，新增 60 秒／32 请求默认热配置；长流和半开使用稳定 owner 与唯一句柄，取消和迟到释放不误动其他请求。",
      "Miora 支持 low／medium／high，小浣熊接收并原样转发 low／medium／high／max；不支持明确报错，不静默降档。权限／refusal 与本地排队错误单独归因。",
      "筛选后全选可批量调整已选账号的同渠道分组或移回未分组；只操作当前可见选择，逐项确认与失败提示，不影响未选账号。",
    ],
  },
  {
    version: "0.1.74", title: "SQLite 进程内写锁、中文上下文压缩校准、按模型空闲超时与到期积分告警",
    categories: ["稳定性", "数据库", "调度", "告警"],
    changes: [
      "SQLite 进程内写锁串行化：Database.transaction() 最外层先取可重入 RLock 再 BEGIN IMMEDIATE，根治高并发写竞争导致的 database is locked（读路径继续走只读池 / WAL）。",
      "上下文压缩与窗口校准（Schema 52 → 53）：中文估算权重由 0.55 修正为 1.0，JSON / 围栏代码块改用结构化占位避免破坏结构，灵犀压缩窗口封顶 100k，并新增 usage_events.input_tokens_estimate 与 TokenCalibrationRepository 按 (渠道, 模型) 自动校准压缩预算。",
      "检索工具与防误杀增强：搜索结果统一补齐 date 字段（string | null）并新增 /v1/tools/fetch 别名路由兼容 DSH；新增 MODEL_IDLE_TIMEOUT_SECONDS 按模型与实际出站 effort 档位覆盖流式空闲超时；新增 credit_expiring 到期积分告警规则；恢复国际版 CodeBuddy 签到能力与前端入口。",
      "小浣熊与 Miora 延迟优化：Miora 同运行时缓存已生效的 tier/effort 状态，跳过重复 update-subagent-models 与 update-effort 控制面往返，并在冷启动同时变更时并发执行；小浣熊 stream_chat 增加排队与上游首字耗时拆解日志。",
    ],
  },
  {
    version: "0.1.73", title: "P2 运维告警去重展示、日志增强、前端恢复与 CORS 白名单",
    categories: ["告警", "日志", "界面", "安全"],
    changes: [
      "运维告警增强：签到连续失败排除已禁用/暂停/已删除账号并补齐昵称、渠道与脱敏展示（完整保留单事件单提醒、token 冷却与签到每日去重）；侧栏未恢复角标按 (rule, scope) 去重计数；出口代理故障（ProxyError / ConnectError / ConnectTimeout）在活跃上报、额度探测与 token 刷新中降为 DEBUG。",
      "Token 与日志修复：凭证时间提取补齐显式 issued_at / iat 回退以准确识别短寿命凭证；日志单行截断按 UTF-8 完整码位边界切分，消除多字节字符尾部乱码；未落库时 /api/logs 内存环补齐 since/level 过滤与非法 since 400 校验。",
      "前端与跨域支持：日志页改为最新在上并支持顶部吸附与「有新日志，回到顶部」提示（保留分类、渠道筛选与归属复制）；告警页补齐九类规则中文名与对象/说明可读昵称；新增 lazy chunk 404 自动单次刷新恢复与空内容 Toast 槽位清理拦截；新增可选 CORS_ALLOW_ORIGINS 精确白名单最外层中间件（默认关闭，支持 Vary 追加与 ACAO 显式覆盖）。",
    ],
  },
  {
    version: "0.1.72", title: "P1 全渠道上游 Bug 修复与防误杀（小浣熊 / CodeArts / CodeBuddy / TRAE / Qoder / OfficeAce / 灵犀 / Zen）",
    categories: ["小浣熊", "渠道兼容", "稳定性"],
    changes: [
      "小浣熊：修复 bind_device 契约（client_device_id_source=web、push_permission=denied）与聊天浏览器设备指纹头、按凭证加锁防并发重复绑定、200108/200109 抢先归 RESTRICTED（3h/12h）、200009 与收窄中文判据归 DEAD、1000007 归 CREDIT、Kimi-K3 精确匹配采样约束（完整保留 v0.1.68 三端领分/F12/双轨续签）。",
      "CodeArts：TM.000010051 归模型级负缓存不再误冻整号 12h；CloudWAF 归 UPSTREAM_SERVER；81011 归内容安全拒答；新增 top_p (0, 1] 与图片 base64 9.5 MiB 本地 400 护栏；日期后缀模型按展示名收敛。",
      "CodeBuddy：11133 归 IMAGE_FORMAT 与图片 MIME 白名单；11101 不支持内容归 INVALID；中和 DSH 11128 指纹；14401 并入模型负缓存；裸 5xx 归 UPSTREAM_SERVER；新增 11153 有界按凭证 LRU 同号抢救（单次 paced 不重复产出）与动态模型旧快照回落。",
      "TRAE / Qoder / OfficeAce / 灵犀 / Zen：TRAE X-Device-Id 归一 ASCII 十进制根治 4011 + 4011 归 ENDPOINT + OAUTH_CALLBACK_BASE；Qoder 业务/登录端点按凭证 realm 选主机 + insufficient_quota 30min 模型冷却；凭证 set_enabled(True) 同步解除硬禁用僵尸态 + OfficeAce APIG.1009 提示与后台 5s 校验；灵犀 403 PermissionDenied 归 RESTRICTED（6h/3d）；Zen 免费档探活默认关闭。",
    ],
  },
  {
    version: "0.1.71", title: "P1 核心引擎、流式收尾、协议清洗与错误分类修复",
    categories: ["稳定性", "协议兼容", "调度", "统计"],
    changes: [
      "流式未走到终态截断时改发出口 error 帧（truncated_stream）不再伪造 stop；修复保活心跳与上游帧同时就绪时吞心跳竞态；异常 finish_reason 按失败记账且零冷却；流内 retry_at 复用可注入时钟。",
      "用量与响应防污染：usage/credit 拒绝负数与 NaN/Inf，Responses 用量排除 bool；非流式聚合用后续分片补齐工具名，Chat 出口 choice 补 logprobs: null；出站自动剥离 store/prompt_cache_retention 并清洗 tools 中非法正则/NUL；Gemini /v1beta 纳入访问日志。",
      "新增 ErrKind.UPSTREAM_SERVER / ENDPOINT / IMAGE_FORMAT 零惩罚分类与图片 MIME 白名单拦截；冷却期重复 RESTRICTED 不再二次升级退避，渠道级整批暂停要求全池可用号全中招且小浣熊降为 1h；失败归因排除 client_disconnect、内容拒绝独立 content_rejected 不占成功率分母、非白名单 error_type 首次告警。",
    ],
  },
  {
    version: "0.1.70", title: "P0 稳定性与安全修复：SQLite 只读池、FD 泄漏回收、跨 Context 崩溃与白名单越权修复",
    categories: ["稳定性", "安全", "数据库"],
    changes: [
      "修复 SQLite 退出线程连接强引用导致的 FD 泄漏（防止长时运行触发 EMFILE），并将主连接 busy_timeout 提升至 30s、为日志与统计查询新增独立只读连接池（ReadOnlyPool + 503 过载保护）。",
      "修复流式保活跨 asyncio Task 退出时 _candidate_scope.reset(token) 抛 ContextVar ValueError 崩溃。",
      "修复模型白名单 glob 被分隔符变体放大导致的越权（deepseek-v4-* 不再命中 deepseek-v4.1-flash）、OTLP 导出禁用 trust_env、/metrics 走全站 request_ip、备份恢复 meta 原子落盘、脚本清理排除 WAL sidecar 与 access_freezes 留存/SQL 分页。",
    ],
  },
  {
    version: "0.1.69", title: "API Key 多选渠道白名单与 Key 级模型别名",
    categories: ["API Key", "路由", "界面"],
    changes: [
      "API Key 渠道绑定升级为多选白名单（逗号分隔、保序去重），全链路适配指定账号、正式分组、模型列表、余额、检索工具与 Miora 媒体预检。",
      "新增 Key 级模型别名（api_keys.model_aliases，Schema 51 → 52），语法与全局 MODEL_ALIASES 一致，优先级高于全局别名并严格校验段格式与目标模型存在性。",
    ],
  },
  {
    version: "0.1.68", title: "小浣熊三端新人积分、F12 提取、自动命名与双轨续签",
    categories: ["小浣熊", "账号维护"],
    changes: [
      "新增「小浣熊账号」独立网关配置分组，集中管理自动领分、自动续签、提前续签窗口（默认 72h）、外部续签服务地址/令牌以及并发节流参数。",
      "首次导入小浣熊自动按手机号优先/UID 兜底命名并异步领取桌面端与移动端新人积分（各 +3000）；行内更多操作新增「新人三端积分」二级/三级子菜单与分端弹窗。",
      "单条/批量导入与重新提取 Key 补齐小浣熊 F12 一键提取脚本，并新增桌面授权换码续签（可复制授权链接至无痕窗口换取全新 30 天会话）及可选外部续签服务协议。",
    ],
  },
  {
    version: "0.1.67", title: "小浣熊新模型命名归一与上下文窗口解析",
    categories: ["小浣熊", "模型目录"],
    changes: [
      "补齐小浣熊连字符版本号模型的规范命名映射（glm-5.4、kimi-k3.1-pro、deepseek-v4.1-flash-1214、sensenova-6.9-flash），使 kimi-k3.1-pro 与其他渠道自动合并并保持新品独立转发。",
      "解析小浣熊上游目录 params.context_window 与 params.max_tokens，补齐模型上下文与最大输出上限元数据。",
    ],
  },
  {
    version: "0.1.66", title: "跨重试未出帧预算与失败首字记录修复",
    categories: ["稳定性", "可观测性"],
    changes: ["增加跨换号和内部重试的未出帧时间上限，复用聚合超时配置，首帧后保持长流语义；补齐已有首字指标在失败落账中的传递，不伪造指标。"],
  },
  {
    version: "0.1.65", title: "Miora 沙箱生命周期冲突与目录错误诊断修复",
    categories: ["Miora", "稳定性"],
    changes: ["优化沙箱生命周期冲突处理，避免临时更新冲突放大运行时重建，并补充安全的目录失败诊断。"],
  },
  {
    version: "0.1.64", title: "目录拉取与后台额度探测跳过已过期不可续签账号",
    categories: ["稳定性", "Miora", "后台任务"],
    changes: [
      "账号目录拉取/预热（account_model_tables）与后台周期额度探测（QuotaProbeTask）统一跳过已过期且不可续签的凭证并清理残留目录缓存，彻底消除过期凭证反复撞 401 产生的 MioraHTTPError 告警刷屏。",
    ],
  },
  {
    version: "0.1.63", title: "到期优先 LRU 均衡分摊、跳过已过期不可续签号与 Miora 预热锁争用修复",
    categories: ["调度", "Miora", "稳定性"],
    changes: [
      "优化全渠道「到期优先」调度：同紧急档内改按 LRU 轮询均匀分摊，不再把全池流量压死在最早到期的少数账号上；快到期号繁忙或不可用时自动落回正常健康账号，并直接跳过已过期且不可续签的账号。",
      "修复 Miora 聊天后台目录预热与正在推理的 stream_chat 争抢 account.lock 导致高频 25 秒目录超时的问题：后台预热改为低并发顺序执行、跳过正持锁/繁忙账号并增加 60 秒冷却去重。",
      "无客户端 tools 请求撞到 Miora 云端工具拦截（client_functions_disabled）且尚未出帧时，允许 1 次无感纯文本新会话自愈重试。",
      "Miora 会话准备期 REST 接口遇 5xx 或 ReadTimeout 时自动清理缓存的 runtime_id 重建健康沙箱；DEAD 现场探额遇 ReadTimeout 自动重试 1 次。",
    ],
  },
  {
    version: "0.1.62", title: "全渠道到期优先与均衡调度热配置、Miora 冷启动目录并发防扎堆优化",
    categories: ["调度", "Miora", "界面"],
    changes: [
      "在「设置 → 后台任务 → 模型与渠道」新增「调度与到期优先」热配置分类，支持一键切换「到期优先」与「均衡调度」并即时保存生效，全渠道（含 Miora 与绑定分组）统一适配。",
      "全渠道自动识别快到期积分（支持分包阶梯与周期截止回落）以及快到期且不可续签的 Token（如 Miora 15 天无 refresh_token 旧票与手动 bearer 账号），在「到期优先」模式下按可配置窗口优先消耗，减少过期浪费。",
      "修复 Miora 重启冷启动或目录过期时并发请求挤入单个已就绪账号导致 MioraQueueTimeout（total=1 tried=1）的问题：就绪检查避开在途繁忙账号，并在提前返回后自动去重后台预热其余账号目录。",
    ],
  },
  {
    version: "0.1.61", title: "Miora GET 拒单换号补齐、连接池宽限回收与账号维护 Token 到期频控",
    categories: ["Miora", "告警", "稳定性"],
    changes: [
      "修复 Miora GET session/endTurn 路径返回 stop_reason=refusal 时遗漏 retryable_before_output 标记导致未出帧拒单不换号的漏洞。",
      "修复 Miora update-effort 偶发 HTTP 400「set effort failed」被误判为模型不支持并跳过整条渠道的问题，改为清理 runtime 引用并按软错换号。",
      "控制类 ACP RPC 在 GET 先收到结果时为 POST 202 增加短暂宽限与流关闭护栏，并将 POST 流收尾隔离在单次取消子任务内，彻底消除二次取消导致 miora-rpc 连接池堆积的问题。",
      "修复换号时单个 Miora 账号目录缺失目标模型误报 400 invalid_request 中断请求的问题，改为按模型级 BLOCKED 跳过该账号并继续轮换池内其他健康账号。",
      "在「设置 → 后台任务 → 账号维护 → token 预刷新」集中提供全渠道「token 到期预警窗口（小时）」与「单账号到期通知最小间隔（小时）」（默认 24 小时，单账号每天最多通知一次；0 表示每次新到期时间都提醒），消除短寿命 token 轮转刷屏。",
    ],
  },
  {
    version: "0.1.60", title: "Miora 未出帧拒单换号、重试首字超时重置与空终态自愈",
    categories: ["Miora", "稳定性"],
    changes: [
      "未向调用端输出任何可见内容且未触碰真实云端原生工具的 Miora 拒单，同号重试仍失败时自动受控换号，不再粘死单号。",
      "内部新会话重试时刷新未出帧首事件超时窗口，避免多轮缓冲耗时叠加触发 120 秒首字超时误杀，同时保持已出帧空闲超时不变。",
      "上游正常结束但未返回正文或工具调用（空终态）时，在未出帧且零云端工具接触前提下自动新开会话自愈 1 次，且不泄漏缓冲思考帧。",
    ],
  },
  {
    version: "0.1.59", title: "Miora 重试漏洞修复、错误归因修正与删除禁用账号",
    categories: ["Miora", "凭证管理", "稳定性"],
    changes: [
      "修复 Miora 先遇 refusal 重试后再遇云端工具拦截时绕过新会话自愈循环的漏洞。",
      "修正有余额零进展拒单、流式超时与上游 5xx 软错误在轮换耗尽后被误记为「额度耗尽」的问题。",
      "凭证批量删除菜单在「无额度账号删除」下方新增「删除禁用账号」，无需上游复查直接删除已禁用账号。",
      "前端批量删除与批量运维选中超过 200 个账号时自动按每批 200 条分片提交并汇总，解决大渠道全选删除报错。",
    ],
  },
  {
    version: "0.1.58", title: "告警全部删除、十条分页与阅读确认",
    categories: ["告警", "界面", "版本历史"],
    changes: [
      "新增经二次确认删除全部分页的告警通知，不解除故障，并保留内部持续事件去重，避免重启后重复提醒。",
      "合并 v0.1.57 的默认每页 10 条与一键全部已读，阅读状态独立于恢复，侧栏按未读数显示。",
      "补齐遗漏的实际发布版本历史，v0.1.57 未独立发布并合入本版本；新增字段提供老库幂等迁移。",
    ],
  },
  {
    version: "0.1.57", published: false, title: "告警列表分页与一键全部已读（未独立发布，合并至 v0.1.58）",
    categories: ["告警", "界面", "版本历史"],
    changes: [
      "告警列表默认每页显示 10 条，支持分页查看历史记录。",
      "新增一键全部已读操作，统一处理未读告警。",
      "依据 Git 发布标签与设计文档补齐遗漏的已发布版本记录；v0.1.47 无发布标签，不虚构条目。",
    ],
  },
  {
    version: "0.1.56", title: "全部运维通知按事件只提醒一次",
    categories: ["告警", "稳定性"],
    changes: [
      "九类自动运维告警在同一未恢复事件内仅首次记录与外发，跨静默窗、跨日和服务重启不重复提醒。",
      "恢复后只更新原记录，新故障可再次提醒；Token 到期时间变化视为新事件，签到失败保留每日每账号最多一次限制。",
      "Token 到期提醒默认窗口改为 1 小时，已有环境或运行时配置不自动覆盖；外发失败保留错误，不重复推送持续事件。",
    ],
  },
  {
    version: "0.1.55", title: "Miora 历史工具名隔离与工具拦截无感自愈",
    categories: ["Miora", "工具调用"],
    changes: [
      "序列化历史对话时将已声明客户端工具名隔离为 caller__ 别名，保留原始请求、工具 ID 与参数。",
      "新增工具拦截重试热配置，默认 2 次；仅在尚未输出可见帧且确实遭遇云端工具拦截或无效工具 JSON 时新开会话纠偏，保持云端输出拒收与分组边界。",
    ],
  },
  {
    version: "0.1.54", title: "Miora 新沙箱域名兼容与模型目录后台刷新",
    categories: ["Miora", "模型目录"],
    changes: [
      "兼容官方 agentos-app.space 子域名 ACP 通路，保留 HTTPS、端口、路径及公网 SSRF 校验。",
      "快速模型列表可返回版本匹配且不超过 1 小时的完整旧目录，并去重后台刷新，减少目录读取卡顿。",
    ],
  },
  {
    version: "0.1.53", title: "自动续签热配置、手动续签入口与快速模型列表",
    categories: ["Miora", "凭证", "模型目录"],
    changes: [
      "新增 Miora 自动续签开关与独立提前续签窗口，热更新生效且不影响手动续签和其他渠道。",
      "支持续签的渠道在账号三点菜单提供手动续签入口，无 refresh_token 的旧 Miora 凭证保持置灰提示。",
      "Miora 绑定的模型列表按订阅与白名单分桶复用完整缓存，减少重复目录请求。",
    ],
  },
  {
    version: "0.1.52", title: "Miora 新旧凭证兼容、批量补全与工具分流",
    categories: ["Miora", "凭证", "工具调用"],
    changes: [
      "同时支持仅 access_token 的旧凭证及带 refresh_token 的可续签凭证，过滤无效占位串并保留合并账号的 project_id。",
      "批量导入可选择就地更新既有凭证，列表显示自动续签或仅短期票状态，老库幂等补充续签能力字段。",
      "未显式绑定 Miora 的多渠道客户端工具请求优先选择健康原生工具渠道；显式绑定、分组边界和云端工具防护保持不变。",
    ],
  },
  {
    version: "0.1.51", title: "Miora 聊天目录加速与排队耗时诊断",
    categories: ["Miora", "日志", "性能"],
    changes: [
      "单渠道绑定 Miora 且精确命中可用文本模型时跳过图片和视频目录，完整列表、别名映射及混合渠道保持原路径。",
      "访问日志追加入口预算等待与 Miora 目录耗时，区分排队、预检和推理阶段，不记录请求内容或凭据。",
    ],
  },
  {
    version: "0.1.50", title: "Miora 对话稳定性与单账号签到启停",
    categories: ["Miora", "签到", "稳定性"],
    changes: [
      "从明确成功的同回合结束事件补齐空 RPC 终态；空回答单列错误并保留用量，不因此换号或重发。",
      "兼容已拒绝原生工具的空确认回执，仍要求同回合匹配与有效客户端工具提案。",
      "目录预检和等待响应头期间监听客户端断开并释放名额；账号菜单支持停止或恢复签到，定时、手动和批量签到均尊重开关。",
    ],
  },
  {
    version: "0.1.49", title: "Miora 分组预检与对话失败处理",
    categories: ["Miora", "调度", "稳定性"],
    changes: [
      "绑定 Miora 的推理优先复用同组同凭证版本的有效目录，就绪后有界收集结果并取消未完成拉取，不借用组外目录。",
      "目录预检监听客户端断开并等待任务清理；自动审批模式切回询问模式，未正常结束的上游响应单列错误，保留工具防护。",
    ],
  },
  {
    version: "0.1.48", title: "Miora 工具交接、目录恢复与错误归因",
    categories: ["Miora", "工具调用", "日志"],
    changes: [
      "客户端工具目录与强制选择统一使用 caller__ 名称和单一 JSON 提案格式，继续校验白名单、参数和 tool_choice。",
      "工具拦截与无效工具响应在统计中使用独立错误码；无法解析的目录快照丢弃会话和运行时引用，保留最后有效目录。",
      "访问日志区分排队超时、队列已满与输入预算超限，不改变限额和重试策略。",
    ],
  },
  {
    version: "0.1.46", title: "账号分组单选与 Miora 会话稳定性",
    categories: ["账号分组", "Miora", "签到"],
    changes: [
      "账号最多新加入一个同渠道分组，移动时校验原归属并事务更新分组版本，不自动迁移旧多组成员或改变 Key 绑定。",
      "Miora 目录编辑锁、共享槽位与拉取纳入同一预算，未完成账号不写负缓存；会话持有连接池租约直到清理完成，回收仅影响后续会话。",
    ],
  },
  {
    version: "0.1.45", title: "Miora 流清理保护与安全连接池回收",
    categories: ["Miora", "稳定性", "模型目录"],
    changes: [
      "保护 POST 流关闭和后台任务清理，避免取消中断造成连接池泄漏；安全回收耗尽的连接池。",
      "修复目录协议异常引发的重复重试风暴，补充目录缓存与连接池回收测试。",
    ],
  },
  {
    version: "0.1.44", title: "Miora 目录异常诊断与损坏会话重建",
    categories: ["Miora", "日志", "模型目录"],
    changes: [
      "绑定账号目录拉取失败日志保留具体错误详情，便于定位协议异常。",
      "目录初始化遇到协议或 ACP HTTP 错误时清空会话和运行时引用，下一次拉取重建通路。",
    ],
  },
  {
    version: "0.1.43", title: "耗尽连接池回收与单账号分组调整",
    categories: ["Miora", "稳定性", "账号分组"],
    changes: [
      "遇到 PoolTimeout 时回收耗尽连接池，让后续请求重建连接，并记录池状态诊断信息。",
      "凭证列表增加单账号分组调整入口，支持查看和更新账号归属。",
    ],
  },
  {
    version: "0.1.42", title: "修复连接池 PoolTimeout 泄漏、Miora 工具收口与全新 Neon2API README",
    categories: ["Miora", "稳定性", "工具调用", "文档"],
    changes: [
      "修复 AcpConnection 在 asyncio.timeout / TaskGroup 嵌套取消下清理被中断导致 httpcore 连接槽位永久泄漏引发全池 PoolTimeout 的问题；扩容 Miora 账号缓存至 1024、目录缓存至 512、连接池上限至 256，并将 httpx.TimeoutException 纳入短重试。",
      "修复 Miora 并行工具调用之间漏写 }（},{\"name\":）、收尾多打 ]（}]}]}）、云端 Windows 假路径二次覆盖回执（Successfully overwrote file）及 File has not been read yet 报错。",
      "重写精简全新独立项目 Neon2API 的 GitHub README 文档，去除冗长历史版本墙。",
    ],
  },
  {
    version: "0.1.41", title: "Neon2API 品牌升级与亮暗自适应钛金图标",
    categories: ["品牌", "界面", "文档"],
    changes: [
      "全局项目名称升级为全新独立项目 Neon2API，同步更新顶栏、登录页、首次使用向导、告警通知、OpenAPI 标题及 GitHub 文档表述。",
      "全新设计「钛金黑曜石 / 亮银钛金」Neon 双色自适应品牌图标：管理台 BrandMark 随亮/暗主题开关实时变亮或变暗，favicon 与 GitHub README 顶部图标同步自适应系统亮暗模式。",
      "底层数据库、会话 Cookie、Docker 服务名与镜像路径保持完全兼容，已部署实例可无感原地升级。",
    ],
  },
  {
    version: "0.1.40", title: "Miora 括号前乱码字清洗与问题标题兜底",
    categories: ["Miora", "工具调用"],
    changes: [
      "清理紧贴在字符串值之后、闭合括号 } / ] 或逗号之前的孤立幻觉字符（如 \"*\"形}}]）以及闭合括号层级间的杂词，消除残余 invalid_json 报错。",
      "支持递归剥离嵌套数组/对象内未声明的 null 字段，并在多问题工具条目漏写必填 question 但提供非空 header 时自动回填，避免长问答表单被误拒。",
    ],
  },
  {
    version: "0.1.39", title: "API Key 原地重置查看最新密钥与 Miora 结构化 JSON 容错",
    categories: ["密钥", "Miora", "工具调用"],
    changes: [
      "已生成的 API Key 支持原地重置：保留原有分组/渠道、白名单、配额及历史统计，原 Key 立即作废并现场展示最新 Key，加密落库后随时可在列表验证登录密码查看最新 Key。",
      "将 Miora 工具调用解析器升级为字符串感知结构化修复管线：统一兼容未加引号伪字段（如 compose_mode: null）、未声明空值字段剔除、括号闭合后中文杂词或提示词复读截断、漏写逗号及多行裸换行。",
      "强化工具交接提示词末尾的 RFC 8259 严格边界约束，减少 gemini-3.8-flash 等模型收尾幻觉，同时保持函数白名单与 JSON Schema 强校验。",
    ],
  },
  {
    version: "0.1.38", title: "Miora 嵌套括号补全、纯文本收尾放行与未知工具拒单自愈",
    categories: ["Miora", "工具调用"],
    changes: [
      "按字符串感知括号栈自动补齐多层嵌套工具调用 JSON 末尾漏写的 1–4 个 ] / }（如深层嵌套数组漏写 ]}），补齐后仍严格执行函数白名单与 JSON Schema 校验。",
      "当本轮被拦截的尝试全部为云端不存在的 caller__* 或未知客户端工具名（零云端真实工具接触）且 tool_choice 允许文本时，正常放行模型的纯文本最终总结回答，消除 missing_client_proposal 误拦。",
      "提示词覆盖有/无 caller__ 前缀的未知工具通知以阻止连续重试原生工具；若模型因未知工具回执在未输出可见内容前触发上游 refusal，自动附带纯文本提醒新开会话单次无感重试。",
    ],
  },
  {
    version: "0.1.37", title: "Miora 工具收口、无进展拒单换号与分组作用域锁定",
    categories: ["Miora", "工具调用", "调度", "密钥"],
    changes: [
      "兼容工具调用 JSON 中与 arguments 同级的超时元数据或已声明参数字段，吸收原生 grep 裸路径不存在报错（tool_error_code=7101）、无前缀客户端工具静默丢弃及混合批次拒绝未归零，消除工具阻断。",
      "Miora 有余额账号遇到零进展 refusal 或 RPC 异常时清空卡死容器缓存、施加 SOFT 短冷却并在同一次请求内无感切换组内健康账号、迁移会话粘性。",
      "API 密钥遵循「分组优先」：绑定分组且渠道设为「自动」时严格锁定在所选分组账号内，不再外溢至未分组渠道，并根据分组自动归属单渠道预检策略。",
    ],
  },
  {
    version: "0.1.36", title: "Miora 长上下文工具 JSON 尾部容错修复",
    categories: ["Miora", "工具调用"],
    changes: [
      "兼容 gemini-3.8-flash 等模型在长上下文工具调用收尾处多打右花括号（如 }}}]} / ]}}）、漏写末尾 }、或在 ] 与 } 之间及尾部多吐孤立杂词的 JSON 变体。",
      "修复后仍强制经过已声明客户端函数白名单与参数 JSON Schema 严格校验，不放宽安全边界。",
    ],
  },
  {
    version: "0.1.35", title: "Miora 空流自动换号、静默工具防挂起与版本历史分段",
    categories: ["Miora", "工具调用", "系统更新"],
    changes: [
      "识别 Miora 上游零 token 空流故障（Empty stream）并转为可重试 502 在同一请求内无感换号，保留模型与工具正常可用。",
      "兼容已产出合法工具 JSON 后紧跟的 489 限流提示不破坏响应；对云端不存在的 caller__* 工具免挂起 pending，消除静默丢弃导致的 pending_at_terminal 误拦。",
      "提示词明确禁止在 Linux zsh 解析报错后执行 uname / pwd / which / ls 探测云端容器环境。",
      "「版本历史」面板在系列内按每 5 个版本自动聚合二级折叠分段，并标注包含当前运行版本的分段。",
    ],
  },
  {
    version: "0.1.34", title: "Miora 免审工具同轮自愈增强与休眠容器自动唤醒",
    categories: ["Miora", "工具调用", "运行时"],
    changes: [
      "吸收 Miora 免审执行的 Linux 语法报错空输出（如 PowerShell 命令落入云端 zsh）、已核验的短 echo 占位及 /workspace/<盘符>:/ 假路径回执，继续等待并强制校验本轮客户端 tool_calls JSON。",
      "提示词明确收到 caller__* 不存在通知时严禁剥离前缀改调原生同名 Write / Bash 工具。",
      "修复云端容器休眠或回收后缓存旧 runtime_id 导致每 15 秒持续报绑定目录拉取失败的问题，自动唤醒并重绑新运行时。",
    ],
  },
  {
    version: "0.1.33", title: "Miora 工具深度收口、489 探额暂停、CodeArts 并发优化与明细置顶",
    categories: ["Miora", "CodeArts", "调度", "统计"],
    changes: [
      "兼容 Miora 免审工具列表型空路径报错、/workspace 模板路径枚举、echo noop/test 占位及多条拼接或 agent cli 未知工具纯文本回执，并支持提取散文/代码块尾部的合法工具提案。",
      "Miora 付费模型收到 489 限流通知时现场复探额度：确认零积分当场自动暂停并换号，仍有余额则按 SOFT 冷却换号；目录协议异常改用 15 秒短重试。",
      "CodeArts 单账号并发会话上限（TM.00001041）不再触发跨账号整组 5 分钟封顶冷却。",
      "「用量统计」页面将「请求明细」面板移至页头描述正下方置顶展示。",
    ],
  },
  {
    version: "0.1.32", title: "Miora 工具防误拦、图片多模态、限流换号与日志复制",
    categories: ["Miora", "工具调用", "多模态", "日志"],
    changes: [
      "Miora 工具桥为客户端函数添加 caller__ 前缀隔离同名原生工具，忽略流式输入预览并吸收空沙箱报错与未知工具文本回执，消除工具调用误拦截。",
      "开启 Miora 内联 base64 图片输入支持，按上游真实 supportsImages 暴露视觉模型能力；外链图片仍返回 400。",
      "识别 Miora ACP 首帧 429/489 rate limit exceeded 文本通知并按可重试限流冷却账号、无感换号。",
      "服务端日志点击归属标签仅复制纯账号并自动筛选该账号日志，同时按整秒对持久化快照与 SSE 实时流去重。",
    ],
  },
  {
    version: "0.1.31", title: "Miora 工具兼容、CodeArts 压缩与日志归属",
    categories: ["Miora", "CodeArts", "日志"],
    changes: [
      "兼容 Miora 多轮工具调用中的字符串参数、顶层参数平铺与转义修复，保留函数白名单与 schema 校验。",
      "放行 Miora 原生工具被拒后的取消提示文本以完成客户端工具恢复；自动硬禁用 11006 冻结账号。",
      "CodeArts 近尾超大工具输出支持兜底压缩；媒体内容接口补充支持 HEAD 预检。",
      "服务端日志每行显示渠道与账号昵称标签，并支持按渠道筛选。",
    ],
  },
  {
    version: "0.1.30", title: "Miora 零积分拒单复探与换号", categories: ["Miora", "调度"],
    changes: [
      "Miora 付费模型零进展下收到 ACP refusal 或 prompt RPC 错误时，在出帧前现场复探账号额度。",
      "确认零积分时当场自动暂停空号，并在同一请求内无感切至组内健康账号及迁移会话粘性。",
      "账号仍有正积分或已有生成进展时保持原受控错误，不误停健康账号也不重放。",
    ],
  },
  {
    version: "0.1.29", title: "Miora 客户端工具交接", categories: ["Miora", "工具调用"],
    changes: [
      "长历史和大量工具定义下，明确将工具调用作为 JSON 提案交给客户端执行。",
      "避免把客户端的 pwsh、read、grep 等函数当作 Miora 原生工具调用。",
      "工具拦截日志增加具体原因及待确认数量，便于按请求 ID 排查。",
    ],
  },
  {
    version: "0.1.28", title: "CodeArts 恢复与断流清理", categories: ["CodeArts", "网关"],
    changes: [
      "账号积分耗尽时按账号处理，分组 Key 继续尝试组内可用账号。",
      "上传超时后的新请求可缩小旧历史后再次尝试，保留近期对话和工具配对。",
      "客户端提前断开时及时关闭上游 HTTP 流并归还并发名额，日志记录断开阶段。",
      "提供 Linux Docker 主机的 CodeArts BBR 路由配置和定时恢复工具。",
    ],
  },
  {
    version: "0.1.27", title: "CodeArts 长对话上传保护", categories: ["CodeArts", "网关"],
    changes: [
      "发送前按 JSON 字节数处理过大的请求，优先压缩旧工具输出，保留系统指令、最新提问和近期消息。",
      "同一 API Key 的相同请求刚发生上传超时后，短时间内再次提交会直接收到错误。",
    ],
  },
  {
    version: "0.1.26", title: "CodeArts 上传超时处理", categories: ["CodeArts", "网关"],
    changes: [
      "CodeArts 上传超时后直接结束本轮，避免重复发送请求或冷却账号。",
      "请求明细单列上传超时，服务端日志记录请求体字节数和耗时。",
      "已出帧后等待上游超时，流式响应返回明确的空闲超时错误。",
    ],
  },
  {
    version: "0.1.25", title: "CodeArts 工具续轮与冷却修复", categories: ["CodeArts", "工具调用"],
    changes: [
      "Responses 将同一轮的并行函数调用合并后转发，并按调用 ID 校验工具结果。",
      "CodeArts 工具历史校验失败按请求参数错误处理，同一渠道停止换号，相关凭证不累计失败或进入冷却。",
    ],
  },
  {
    version: "0.1.24", title: "账号凭证重新提取", categories: ["凭证管理", "Miora"],
    changes: [
      "账号菜单新增「重新提取 Key」，可用已保存的刷新令牌续签、重新授权或粘贴新凭证。",
      "成功后自动更新当前账号，并保留昵称、标签、分组、限额、历史和手动暂停状态。",
    ],
  },
  {
    version: "0.1.23", title: "Miora 工具交接与分组日志修复", categories: ["Miora", "工具调用", "分组"],
    changes: [
      "Chat Completions、Responses 与 Anthropic Messages 共用工具桥，适用于支持客户端函数的 Agent。",
      "确认原生工具权限已拒绝且工具失败后，本轮可返回新的客户端函数提案；仍校验名称和参数，由调用端执行。",
      "批量回传和继续使用已有结果。拒绝未确认、原生工具已执行或没有有效提案时仍报错，不自动重发。",
      "分组 Key 选号失败时保留该 Key 的渠道和分组，CodeArts 分组不再被误记成 CodeBuddy。",
    ],
  },
  {
    version: "0.1.22", title: "Miora 本地工具实测确认", categories: ["Miora", "验证"],
    changes: [
      "记录 v0.1.21 在 Miora 真实上游的 3 轮本地读文件及回传验证。",
      "本版没有新增功能修复，保留既有工具权限与拦截规则。",
    ],
  },
  {
    version: "0.1.21", title: "Miora 本地工具提案兼容", categories: ["Miora", "工具调用"],
    changes: [
      "本地函数提案带有 id 或 index 时仍可正常转发；网关自行生成调用标识。",
      "云工具拦截不变；被拦截后，客户端发起的新请求仍可走本地工具回传。",
    ],
  },
  {
    version: "0.1.20", title: "Miora 本地工具兼容与目录刷新", categories: ["Miora", "模型列表"],
    changes: [
      "兼容更多已声明的本地函数提案，由客户端执行并回传；云工具拦截不变。",
      "过期模型目录在启动时后台刷新，管理员也可在模型列表手动刷新；失败保留旧快照。",
    ],
  },
  {
    version: "0.1.19", title: "Miora 云工具拒绝异常收尾", categories: ["Miora", "工具调用"],
    changes: [
      "云工具权限被拒绝后，如果上游断流或超时，不换号重发已提交的回合，保留已上报用量。",
      "拒绝回执的 HTTP 200 正文若含 JSON-RPC 错误，不再当成确认成功。云工具拦截规则不变。",
    ],
  },
  {
    version: "0.1.18", title: "Miora 工具回合重发修复", categories: ["Miora", "工具调用"],
    changes: [
      "云端工具仍拒绝；拒绝回执失败时不换号、不重发已经提交的回合。",
      "上游返回无效客户端工具时明确报错，不再误报凭证池不可用，并保留已知用量。",
    ],
  },
  {
    version: "0.1.17", title: "账号维护队列与 Miora 容错", categories: ["账号维护", "Miora", "系统更新"],
    changes: [
      "预刷新、签到和额度探测等共享有界队列，默认全局并发 2、每渠道 1，可热更并查看日志。",
      "Miora 异常终态和未完成的续写明确报错，不自动重发；用量保留有效计数和零值，不累加同一轮的重复快照。",
      "官方镜像未发布或校验失败时保留旧服务，不回退到主机编译。已有独立更新助手需单独同步。",
    ],
  },
  {
    version: "0.1.16", title: "Miora 空回复与回合错误修复", categories: ["Miora", "网关"],
    changes: [
      "空白或只有思考的回复不再标记为成功；云端工具拦截有独立错误，不再误报账号池不可用。",
      "这两类失败不会自动换号或重发，不放开云端工具执行。",
      "Miora 的 GPT 6 Astra 达到输出长度限制时返回实际终态，不自动续写付费回合。",
    ],
  },
  {
    version: "0.1.15", title: "管理台版本历史", categories: ["管理台"],
    changes: ["「更新系统」下方新增版本历史，按版本系列分组，可展开查看每次发布的简介和原始发布说明。"],
  },
  {
    version: "0.1.14", title: "一键更新不再重复构建官方镜像", categories: ["系统更新", "部署"],
    changes: [
      "更新助手优先拉取与目标提交匹配的官方 AMD64 / ARM64 镜像，避免主机编译触发 Docker Buildx 退出码 102。",
      "保留备份、健康检查和自动回滚；镜像不可用或校验失败时才走原来的受限构建。",
    ],
  },
  {
    version: "0.1.13", title: "Miora 目录超时与网关稳定性", categories: ["Miora", "网关"],
    changes: [
      "Miora 单账号目录加载时限由 8 秒提高到 20 秒，超时后 15 秒可重试；旧缓存仅可在同账号、同权限版本下复用。",
      "处理迟到的 ACP 响应并改善超时诊断；不自动重发已提交的推理，未宣称修复上游偶发推理超时。",
      "Playground 与兼容 API 统一暂停、媒体端点校验和响应保活；失败或取消时释放并发名额，回退模型仍遵守白名单。",
      "限制请求与旧库凭证的 JSON 嵌套深度，避免异常数据中断处理。",
    ],
  },
  {
    version: "0.1.12", title: "Miora 工具模型清理与媒体标记", categories: ["Miora", "模型"],
    changes: [
      "下架未通过文件工具测试的 Miora gpt-6-sol，不影响其他渠道的同名模型。",
      "保留图片、视频模型，在账号模型弹窗和模型目录标记为「媒体专用」。",
    ],
  },
  {
    version: "0.1.11", title: "远端备份与凭证维护", categories: ["备份", "凭证", "Miora"],
    changes: [
      "新增阿里云 OSS / SFTP 数据库备份，支持计划、手动备份、保留份数，以及下载和暂存恢复。",
      "批量导入跳过已有账号并显示原因；删除、探测和签到结束后不再等列表刷新才能操作。",
      "Miora 确认为零积分时先暂停，48 小时后成功复查仍为零才删除；积分恢复则自动启用。",
    ],
  },
  {
    version: "0.1.10", title: "换用 Miora 官方头像", categories: ["Miora", "界面"],
    changes: ["凭证列表、统计等入口统一显示本地打包的 Miora 官方头像，不依赖外部 CDN。"],
  },
  {
    version: "0.1.9", title: "导入元数据、分组与请求归属", categories: ["凭证", "分组", "统计"],
    changes: [
      "单条导入保留原标签和备注，手工填写的昵称优先；批量导入可为账号选择或新建分组。",
      "分组编辑显示已有分组；请求历史、实时明细和 CSV 新增「分组」列，记录调用当时的归属。",
    ],
  },
  {
    version: "0.1.8", title: "ARM64 镜像与项目入口", categories: ["部署", "界面"],
    changes: [
      "正式镜像同时支持 Linux AMD64 与 ARM64，可用于 ARM VPS。",
      "管理台右上角仓库入口指向本项目 a06342637/2apis。",
    ],
  },
  {
    version: "0.1.7", title: "更新活动日志与国际版登录", categories: ["系统更新", "登录"],
    changes: [
      "一键更新分阶段记录活动，显示耗时和等待报告；刷新页面可以继续查看。",
      "CodeBuddy 国际版获取登录链接支持连接入口切换、计时、取消及超时重试。",
    ],
  },
  {
    version: "0.1.6", title: "Miora 并发和流式修复、凭证管理增强", categories: ["Miora", "凭证"],
    changes: [
      "改善多账号并发调度、流式超时和取消清理；通知、推理和控制分用连接池，避免满载时互相阻塞。",
      "凭证支持下载 JSON 或复制到剪贴板；新增批量删除、二次确认与逐项失败提示。",
      "完善多行邮箱 Cookie 导入、会员剩余时间与积分包到期展示。",
    ],
  },
  {
    version: "0.1.5", title: "批量导出选中凭证", categories: ["凭证"],
    changes: ["可按账号、分组或渠道勾选，去重后导出一个可重新导入的 JSON；沿用原权限和审计规则。"],
  },
  {
    version: "0.1.4", title: "Miora 会员权限与账号列表改进", categories: ["Miora", "凭证", "界面"],
    changes: [
      "账号显示会员状态，模型按账号实际权限调度，并标注套餐要求和不可用原因。",
      "Miora 可批量粘贴 JSON、Cookie 或 token，并使用邮箱作为昵称；凭证页支持折叠账号组。",
      "改善 Key 列表及短屏弹窗，并修复限额和模型策略保存问题。",
    ],
  },
  {
    version: "0.1.3", title: "凭证、设置及统计异常修复", categories: ["凭证", "统计", "系统更新"],
    changes: [
      "修复 CodeArts / OfficeAce 异常到期时间引发的导入错误，并防止上游提示缩短已有冷却。",
      "修复设置保存、无效统计时间触发全量查询，以及更新助手的非 ASCII 密钥兼容。",
    ],
  },
  {
    version: "0.1.2", title: "Miora 认证与并发修复", categories: ["Miora", "凭证"],
    changes: [
      "刷新票据时验证账号身份，拒绝不同账号或无法识别的新票据；修复异常元数据导致的导入失败。",
      "改善媒体任务和文本模型的并发锁处理；支持识别 Miora accessToken JSON 和 Bearer JWT。",
    ],
  },
  {
    version: "0.1.1", title: "Miora 与系统稳定性修复", categories: ["Miora", "网关", "系统更新"],
    changes: [
      "排队后重读 token 并复核暂停状态，修复暂停/无效请求的统计分类，以及自动登录与刷新并发覆盖。",
      "改善媒体任务取消和防重复提交、固定图片尺寸、Key 到期校验与页面迟到响应处理。",
      "更新助手重启时保留 socket 目录，避免应用容器失联。",
    ],
  },
];

export type ReleaseSubgroup = {
  key: string;
  label: string;
  releases: ReleaseNote[];
};

const SUBGROUP_SPAN = 5;

function buildSubgroups(series: string, releases: readonly ReleaseNote[]): ReleaseSubgroup[] {
  const buckets = new Map<number, ReleaseNote[]>();
  for (const note of releases) {
    const patch = Number.parseInt(note.version.split(".")[2] ?? "0", 10);
    const bucket = Math.floor((Math.max(Number.isFinite(patch) ? patch : 0, 1) - 1) / SUBGROUP_SPAN);
    const list = buckets.get(bucket);
    if (list) list.push(note);
    else buckets.set(bucket, [note]);
  }
  return [...buckets.entries()].map(([bucket, items]) => {
    const oldest = items[items.length - 1].version;
    const newest = items[0].version;
    const label = oldest === newest ? `v${newest}` : `v${oldest} – v${newest}`;
    return { key: `${series}:${bucket}`, label, releases: items };
  });
}

export function groupReleaseNotes(notes: readonly ReleaseNote[]) {
  const ordered = [...notes].sort((a, b) => b.version.localeCompare(a.version, "en", { numeric: true }));
  const groups = new Map<string, ReleaseNote[]>();
  for (const note of ordered) {
    const series = note.version.split(".").slice(0, 2).join(".");
    const releases = groups.get(series);
    if (releases) releases.push(note);
    else groups.set(series, [note]);
  }
  return [...groups].map(([series, releases]) => ({
    series,
    releases,
    subgroups: buildSubgroups(series, releases),
  }));
}
