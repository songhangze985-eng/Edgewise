# Edgewise 架构治理

## 系统与状态所有权

基线为 891504a。练习、准备和复盘同时为知情同意下的研究采集提供事件。研究同意周期、匿名访问、离线练习、数据回放和本地降级均属于现有契约。生产环境启动条件见 app.config 和 app.main。

| 边界 | 权威状态或规则 | 调用方向与约束 |
| --- | --- | --- |
| 路由和界面 | src/App.jsx、features、components/ui、styles/tokens.css | 页面使用 Zustand、API 和浏览器能力 hooks。CSS Modules 管理局部样式。 |
| 登录、设置、练习现场 | stores/authStore、settingsStore、sessionStore、resumeStore、lgdStore | 身份快照使用 Zustand persist。群面本地记忆与服务端练习记录生命周期不同。 |
| 浏览器侧研究 | stores/researchStore、researchStatsStore、surveyStore、research/track | 问卷按账号和同意周期校验。离线事件按用户分队列并带事件 ID 重试。 |
| HTTP、鉴权和提示 | src/api/client、backend/app/api/deps、core/security、toastStore | Axios 设置令牌与错误提示，群面流另走 fetch。FastAPI 依赖检查令牌、撤销状态和管理员角色。 |
| 面试及内容 | services 内的会话、评分、简历、题库、群面、测评等模块及 app/data | API 接收 schemas 中的模型。评分器生成结果，服务写入会话；浏览器支持部分离线计算。 |
| 研究 | research/events、pipeline、derive、survey_engine、admin_stats | 从事件写入、派生字段到问卷与报表。题目版本与 Redis 键集中于 research/keys。 |
| 存储与可观测性 | core/mongo_client、redis_client、index_store、rate_limiter | Mongo 文档、Redis 缓存/索引/计数及本地 JSON 恢复各有语义。缓存遥测归 redis_client。 |
| 配置与构建 | app/config.py、vite.config.js、src/config、content/tasks | 环境变量由后端设置与构建入口读取。静态任务由 scripts/build-tasks.mjs 生成。 |
| 验证与运维 | package.json、scripts/run_backend_tests.py、.github/workflows/autoloop-ci.yml | Node 单测、分层 E2E、隔离临时目录中的 Python unittest、Autoloop 检查。 |

## 依赖盘点

对 src 的本地 JS/JSX import、re-export、字面量动态 import 和 backend/app 的 Python AST 导入扫描。基线前端 183 个模块、516 条静态边；后端 115 个模块、351 条非函数内导入边，两者的静态图均无多模块强连通分量。扫描不追踪运行时注册、字符串拼接和外部进程。

- 包含延迟导入时，前端 authStore → api/auth、api/research → api/client → authStore。
- 后端 events → pipeline → derive、survey_engine → events，派生又通过 referral_reward_service、referral_service 回到 pipeline。这里同时涉及入库、派生重试和奖励幂等，拆分前需要验证重放顺序。
- services/seed_service 与 resume_questions → api/v1/questions 的反向依赖仅为构造题目记录。

## 决策与进度

- 891504a 基线通过 62 项 Node 单测、118 项后端测试、172 项分层 E2E 和生产构建。分层 E2E 由仓库脚本执行，真实浏览器和线上数据库仍需单独验证。
- 题目记录构造独立于 FastAPI、Redis。调用方统一依赖 services/question_record；将它放在文本解析器会迫使结构化种子和简历调用方依赖导入格式。用 AST 测试阻止业务服务重新导入 API 层。

## 优化任务池

| 事项 | 依据与验证要求 |
| --- | --- |
| 题库缓存 | 路由直接修改私有遥测并使用 json 却缺少导入。需验证冷读、命中和写后失效。 |
| 上传大小限制 | 简历和题库各实现一次分块读取与 HTTP 413。保留大小、错误正文、空文件处理。 |
| 可选身份 | 面经与分享路由重复相同依赖。验证访客、撤销令牌及存储错误传播。 |
| 问卷资格 | 统计分母与实际投放各有一个条件解释器。复合 agent 条件会命中通用前缀，改变命中人群须先确认研究口径。 |
| 浏览器身份 | Axios、群面流和研究队列各读登录快照。保留跨账号切换及 localStorage 不可用行为。 |
| 报告等级 | 仪表盘重复等级颜色规则。用户成长段位和雷达点评有独立阈值。 |
| 延迟循环 | 分别复审 401 清理、研究重放和奖励链。 |

### 问卷资格（已迁移）

survey_engine 提供 survey_condition_matches 和 get_survey_state。统计 loader 本就依赖同意周期答案与问卷定义，因此直接调用该模块即可。投放与统计均保留旧规则的字段优先级和未知条件处理。YAML 中三个 agent 复合条件的实际解释由研究负责人确认后再调整，以免改变历史统计分母。

### HTTP 文件上传（已迁移）

两个路由通过 app.api.uploads 读取文件，共享 10 MiB 上限、64 KiB 分块和 413 响应正文。提取文本、空文件错误和上传后的业务处理由各路由决定。边界测试覆盖多块恰好达到上限和超限拒绝。

### 访客身份（已迁移）

面经与结对只读路由共用 app.api.deps.get_optional_user 和已有 bearer_scheme。会话凭据检查统一调用 get_current_token_payload，用户查询故障继续向上传播。比较迁移前后排序后的完整 OpenAPI JSON，内容相同。回归测试覆盖访客、撤销、已登录以及查询异常。

### 分数展示（已迁移）

仪表盘、分析页、单场报告均通过 scoreGrades 取得分数对应的样式等级。70、80、90 三个分界点只在 scoreLevel 判断一次，等级文本与字母从同一行取值。保留已有函数接口、数值字符串与缺失值显示。用户跨场次成长段位仍归 userStats 管理。

### 浏览器登录快照（已迁移）

持久化键和 Zustand 封套读取由 stores/persistedAuth 管理。Axios、流式群面、问卷作用域和离线研究队列使用同一快照格式。研究逻辑每次读取时同时取得账号、令牌和同意记录。独立的浏览器冒烟脚本仍以字面量构造旧格式，作为外部客户端兼容样本。

### 前端身份循环（已消除）

应用入口在 React 挂载前把 authStore.clearSession 传给 Axios 响应处理。401、主动登出以及恢复登录失败复用同一状态更新。传输层无需反向加载 store 或单独写入 Zustand 封套；403 等其他错误仍按原有 toast 规则处理。Axios 适配器测试覆盖六个公共入口、私有页重定向参数和原错误的传播。重新扫描 184 个前端模块，包含字面量动态导入的依赖图也无循环。

### 依赖约束

Node 单测调用项目已有的 Vite 解析器，检查 src 内可解析的相对 import、re-export 和字面量动态 import。使用临时双模块回环验证过错误报告。后端单测用 Python AST 和 graphlib 检查 app 的导入时依赖，另对 services 内的函数体检查反向 API 依赖。这两项检查随现有 CI 单测执行。

```mermaid
flowchart LR
    Entry[main.jsx] --> Auth[authStore]
    Entry --> Client[Axios client]
    UI[features / components] --> Stores[Zustand stores]
    Stores --> API[src/api]
    API --> Client
    Client --> Routes[FastAPI routes and dependencies]
    Routes --> Domain[services]
    Domain --> Research[research event pipeline]
    Domain --> Data[core index and document access]
    Research --> Data
    Data --> Mongo[MongoDB / fallback JSON]
    Data --> Redis[Redis]
```

Chrome、真实临时 Redis、FastAPI 和隔离 JSON 后备存储已通过 research_smoke.py 的浏览器问卷显示/提交、分组并发和 HTTP 同意/后测验收。本次未连接在线 MongoDB。

### 后端测试发现

CI 的实际入口使用 unittest。旧布局中四个文件的 15 个函数没有出现在发现列表，包括研究统计的 8 项；群面另有两个函数通过一个包装用例运行。改为 TestCase 后所有用例可独立定位，移除了机构统计用例的双运行器注册。保留原断言；新增检查可发现裸露的 test_ 函数及缺少包标记的测试子目录。

### 题库列表缓存（已迁移并修复）

真实 Redis 上复现了冷读非空题库抛出 NameError。路由现通过 redis_client.load_question_catalog 取得有序记录，在路由内继续按用户、类型、难度和类别过滤。缓存模块负责 JSON 编解码和命中遥测。题目写入和索引成员增删均使列表失效；回填时 WATCH 成员集合与本次读取的记录键，防止并发编辑后旧快照写回一小时。保留旧键、列表格式和 TTL。临时 Unix socket Redis 验证连续读命中、成员增删以及读写交错，后端 140 项通过。

### 客户端事件回执（已迁移）

events 负责追加、恢复和查询持久事件；client_events 负责客户端资格检查、重试回执及向 pipeline 派发。API、状态监控、研究服务、故障注入测试和冒烟脚本均改用该入口。底层事件模块不再导入派生器或反向调用流水线。保留回执阶段名、日志名称、处理先后及旧回执恢复，后端 140 项通过。包含延迟导入的后端循环已由六个模块降为五个。

### 派生字段所有权（已迁移）

auto_fields 封装同意周期键、Redis 旧值与 Mongo 文档合并、计数 CAS、别名及来源元数据。问卷、盲评和机构统计读取字段时无需加载派生规则。报告通过一次 get_auto_snapshot 在同一主文档版本上读取值和来源。所有直接调用方和脚本已迁移。计数提交后中断、重新同意与旧元数据恢复覆盖在 140 项后端验证内。

### 激活统计与邀请关系

研究派生、机构和邀请统计复用 experiment_config 的练习资格规则，保留 demo、实验指派练习和后测的排除条件。邀请人到受邀者的索引由 index_store 读取并从 users 文档补齐，绑定和查询共用一个键生成函数。研究侧读关系时无需导入能发事件的绑定服务。140 项后端测试通过。

### 研究流水线循环（已消除）

派生器更新字段并向流水线返回本次是否首次达到激活条件。流水线在发放外层问卷前完成邀请人的事件派发与奖励记录。由流水线显式处理嵌套事件，奖励账本服务无需反向导入派发器。迁移前后运行同一激活测试，二次查看反馈均只产生一条现金奖励记录，来源 ID 可追溯至受邀者。全量后端 141 项通过。

重新解析当前源码，119 个后端模块含函数内导入在内共有 389 条依赖边，已无多模块循环。Python CI 约束现覆盖函数内导入，没有循环白名单。

### 跨端实验配置

七个按实验臂锁定的功能开关存于 research/experiment_features.json。Python 随 app 资源读取，Vite 构建时打包进浏览器；沿用两端 FORCED_BY_ARM 接口。无需运行时请求或同步生成副本。四个实验臂与未分组行为在迁移前后通过矩阵测试。生产构建及 test:all 通过。

### 浏览器语音识别

群面、单面、编程与挑战通过 browserSpeech 管理识别器。device 统一选择原生或 webkit 构造器，React hook 管理累计文本和界面状态。适配器保留每个非空最终片段的回调，以及整批最终和临时文本。生产构建和 test:all 通过；用浏览器接口替身验证了 resultIndex、空白片段和多结果顺序，尚未实测物理麦克风。

### 事件计数与回放

9 个可恢复计数事件的写入与回执证据检查使用同一张字段表。追加基线测试逐个验证主字段、旧别名和源事件 ID，再迁移生产分支。重选、首次练习前消息与指派追问的过滤保持原有条件。反馈展示、演示停留的旧事件名复用同一规则。142 项后端测试通过。

### 报告组件

表达和仪态两块报告先前各自声明了相同的 MetricCell，且使用同一个 CSS Module。两个调用方现共用 analytics/MetricCell，原标签结构、可选提示及样式均保留。两者遍历追问的条件不同，仍由各报告负责。

## 下轮复审

- 比对前后端单面九类题型的共同标识、权重及两端有意不同的提示文案，检验离线入口。
- 复审 LGDRoom 的计时、阶段推进、订阅清理与 LGD store 的所有权；用真实浏览器验证交互后才能确认拆分安全。
- 复核各 API 异常及重试策略，特别是认证过期时已有请求和新会话交错的情形。
- 三项 agent 复合条件 E1、E2、E7 的解释影响研究样本，仍待研究口径确认。

### 单面题型目录

九类题型的代码、名称、权重和展示顺序共用 data/single_interview_taxonomy.json。大厅文案和面试官的多题提示、考察点与风险标记保留各自的数据形状。两端各自导出既有结构，60/40 汇总由分项权重计算。迁移前后逐字段比较了两端完整目录；浏览器构建直接打包资源，离线使用无需请求 API。68 项前端单测、142 项后端测试、172 项分层检查及生产构建通过。

### 单面分类优先级

在线和离线分类均按 interview_classification.json 顺序匹配。共同标题模式、类别和简历专属类型只定义一次；两端原有特定用语在规则内显式标注。逐个标题词、混合标题与类别／类型组合对照基线实现，两端均保留此前结果。新增两端优先级与特定词的回归用例。

### 账号切换与迟到响应

在真实 Zustand store 和 Axios 拦截器上控制响应顺序，复现 A 的资料请求成功后覆盖 B 的用户信息。资料请求、退出和推荐绑定现在使用操作开始时的令牌。会话更新前复核内存与持久化身份；旧请求的 401 继续传给调用方，同时保留新账号及所在页面。三个退出入口仅在确实退出后跳转。移除了没有消费者的 bootstrapped 状态及其八秒定时器，避免超时回调再次持久化旧快照。

回归覆盖切换后的资料成功、资料 401、退出成功，还保留当前会话的 401 导航校验。该验证范围为身份状态和相应跳转，其他业务 store 的迟到响应须分别审查。

### 群面阶段与房间时钟

房间状态、进度条、快进、抢答权重和语速从 phasePlan.js 读取浏览器阶段顺序与时长。服务端的逐阶段时长优先，缺失的阶段沿用本地默认值。过期阶段回调在取消语音或清理座位前返回。新增真实 store 用例覆盖部分覆盖配置、倒计时及终态。

在生产构建上用 Chrome 打开带模拟房间 API 的练习，点击入座及快进，依次观察到审题、按序发言、自由抢答、总结汇报、考官追问。71 项前端单测、143 项后端测试、172 项分层检查通过。下一步复核提交评分后立即切换房间时迟到响应的归属。

### 任务页构建与产物校验

Markdown 是任务内容来源。每次启动开发服务器和生产构建都会重新生成任务页面，过去即使输入相同也会修改已跟踪清单的时间戳。现保留 generatedAt 对外字段，清单内容未变时沿用原值。回归测试在临时目录从零生成，对照已发布清单的任务数据、页面目录、HTML 和 sitemap，再验证重复构建与修改源文件两条路径。旧实现可复现时间戳断言失败；修复后生产构建对 public 无差异，全量测试通过。

### 评分期间切换群面房间

在生产构建的 Chrome 中挂起 A 的评分请求，进入 B 并确认已到审题阶段，再放行 A 的响应。旧实现会结束 B，并把 A 的交接报告标为 B，虽然历史练习仍归 A。房间路由现按房间 ID 挂载独立组件实例。评分、指标和结束阶段由 store 一次发布；只有仍在场的房间才能发布此状态或打开跟进卡。同一账号切换房间后仍保存已提交的练习，账号切换后会丢弃尚未处理的评分响应。

回归使用真实路由、生产页面及可控 HTTP 接口，断言 B 仍处于审题、交接报告属于 A、A 的历史练习恰保存一次且分数正确。已接入 CI，生产构建和全量测试通过。共享历史列表的会话切换及创建到完成之间的账号变化仍需独立复核。

### 练习历史与账号归属

对真实 Zustand store 和 Axios 适配器控制响应顺序，复现账号切换后界面仍读到上一账号的练习。历史 store 在令牌变化时同步恢复初始状态；概览、最近练习、创建及完成请求显式绑定起始令牌。在异步边界复核当前身份，旧请求结束时不修改新账号的列表、错误和加载状态，也不再发起后续完成请求。初始雷达图复用空列表的聚合结果。该批覆盖共享历史 store；各练习页面直接调用 API 的流程另行复核。

验证包含 A 的刷新和创建被挂起，B 登录并完成刷新，然后放行 A。断言切换瞬间的列表为空、最终列表属于 B、旧创建请求未继续提交完成。73 项前端单测、143 项后端测试、172 项分层检查、生产构建及 Chrome 群面切换回归通过。
