# duomiT 开发策略与阶段执行计划

> [!IMPORTANT]
>
> 本计划是《duomiT 智能组织核心框架与开发纲领》的执行层文件。核心纲领规定产品公理和不可突破的边界，本计划规定开发顺序、架构落地方式、阶段门禁、测试证据和停止条件。两者冲突时以核心纲领为准，并立即停止相关实现。

- 状态：开发执行基线
- 制定日期：2026 年 11 月 24 日
- 纲领基线：截至 2026 年 11 月 24 日的最新版，包含普通用户入口、Membership、工作台投影、Task Command、Execution Grant、五类边界及成员退出接管规则
- 上位文件：[《duomiT 智能组织核心框架与开发纲领》](./CORE_FRAMEWORK.zh-CN.md)
- 界面规范：[《duomiT 用户界面设计规则》](./UI_DESIGN_GUIDE.zh-CN.md)
- 适用范围：核心内核、首批四个能力域、普通用户工作路径、执行沙盒、经验闭环、资产迁移和首个可部署版本

## 计划目标

开发工作的目标不是在现有原型上不断增加页面、节点和模型调用，而是用可验证的阶段交付，建立一个符合核心纲领的智能组织运行内核。

本计划必须同时保证：

1. `Need`、`Workflow`、`Builder`、`Run` 保持为四个可独立建设、评测、学习和迁移的能力域。
2. Task 始终属于 Workflow，普通用户通过 Membership、工作台投影和 Command 参与工作。
3. 模型、Agent、界面、消息代理、调度器和沙盒实现都保持可替换，不能成为隐藏中心。
4. 组织身份、成员权限、部署、网络和执行沙盒始终分离。
5. 每个阶段都产生机器可验证结果和人可理解的可视化证据。
6. 未通过阶段门禁的功能不能以“以后补测试”为由进入下一阶段。

## 文件权威和变更顺序

开发决策按以下顺序受约束：

```text
核心框架与开发纲领
→ 架构决策记录 ADR
→ 本开发策略与阶段计划
→ 里程碑验收标准
→ Issue 与实现任务
→ 代码、Schema、测试和可视化证据
```

低层文件不得反向修改高层语义。实现发现纲领无法落地时，应提交问题证据和纲领修订提案，不能在代码中静默采用另一套模型。

以下变更必须先形成 ADR：

- 新增或拆分能力域
- 改变 Workflow、Task、Experience、Artifact 或资产包的所有权和状态语义
- 改变身份、Membership、角色或授权模型
- 新增跨域直接依赖、共享数据库或新的中央服务
- 改变通信交付、顺序、幂等和恢复语义
- 改变执行沙盒、网络、凭据或副作用边界
- 引入新的运行时框架、消息中间件、数据库或 UI 技术栈
- 允许当前阶段明确禁止的功能进入核心范围

ADR 必须说明被影响的产品公理、候选方案、选择理由、失败方式、迁移方式、回滚方式和验证证据。

## 当前实现基线

### 仓库现状

当前仓库是 Python 参考实现，具有以下特征：

| 项目 | 当前状态 | 本计划中的处理 |
| --- | --- | --- |
| 语言与依赖 | 当前参考实现主要使用 Python，项目声明 3.14 以上，无运行时第三方依赖 | 保留参考实现和测试意图；Python 3.14+ 只约束 Python 组件，目标平台采用受控的多语言技术栈 |
| 数据与状态 | 多个 SQLite 参考存储 | 保留可验证语义，逐步迁移到明确聚合和端口，不把共享 SQLite 当领域契约 |
| 契约 | 已有严格输入、版本引用、Schema registry 和安全错误 | 优先复用并升级为正式内核契约 |
| 身份 | 已有本地身份、组织身份、Membership、设备与会话参考实现 | 保留测试意图，按 Organization、Principal、Membership、Role Binding、Access Session 重构 |
| Artifact 与授权 | 已有不可变 Artifact、精确 Grant 和撤权复核 | 作为正式 Artifact 和 Execution Grant 设计的候选基础 |
| 事件与运行 | 已有事件日志、事务性发件箱、幂等、审批和恢复测试 | 复用经过验证的模式，重新绑定 Workflow 与能力域语义 |
| 四域对象 | 已有 Need、Workflow、Build、Run 规格和固定交接 | 保留验证逻辑，去除固定中央流水线假设，Build 改为 Builder 能力域 |
| 工作区 | Project 和 Task 是当前本机顶级对象 | Project 降为视图；Task 迁入 Workflow 聚合 |
| UI | Tkinter 桌面参考壳层和 FlowDraft 编辑器 | 仅作参考适配器，不作为核心架构；新增独立只读架构验收台 |
| 测试 | unittest、边界测试和大量安全负例 | 保留并扩展为阶段证据、故障测试和视觉回归体系 |

2026 年 11 月 24 日的首次本地审计使用 Python 3.10，发现 161 个测试，其中 158 个通过，3 个本地 HTTP 测试因当前受限环境不允许绑定回环端口而报错；该结果只用于识别遗留测试规模，不能作为正式支持基线。将最低版本提升到 Python 3.14 后，使用 Python 3.14.4 完成了全仓语法编译；截至 2026 年 11 月 27 日，200 个不依赖 Tk 的测试已在允许本机回环端口的环境全部通过。当前解释器未包含可选 `_tkinter` 组件，旧桌面适配器的 8 个测试仍需在完整 Tk 环境验证。P0 必须保持内核测试不受可选 UI 依赖阻塞，并为桌面适配器建立独立环境基线。

### 代码处理分类

重构前必须为现有模块建立迁移清单，并使用以下四种结论，不能默认全部保留：

| 分类 | 含义 | 当前候选 |
| --- | --- | --- |
| 直接保留意图 | 语义符合纲领，只需迁移目录和名称 | 严格契约、内容摘要、安全错误、Schema 兼容测试 |
| 重构后保留 | 核心意图有价值，但对象边界需要改变 | 身份、会话、Artifact、事件日志、配置快照、运行恢复 |
| 降级为适配器 | 有演示价值，但不能决定核心模型 | Tkinter Desktop、demo server、FlowDraft 编辑器、模型 Provider |
| 停止迁移 | 与新纲领冲突或形成重复对象 | 脱离 Workflow 的顶级 Task、固定四域流水线、由 UI 持有权威状态的路径 |

任何模块只有在迁移清单中明确其新归属、保留测试和删除条件后才能进入新内核。

## 技术栈决策基线

本节的正式决策记录为 [ADR-0001：受控多语言技术栈](./adr/0001-controlled-polyglot-stack.zh-CN.md)。技术栈发生职责变化时必须先修订或替代该 ADR。

### 结论

duomiT 的目标不是“用 Python 写完整个平台”，也不是“每个模块自由选择当前最热门的技术”。目标是一个**受控的多语言系统**：每种语言只承担其明显擅长的职责，跨语言边界一律服从同一套组织、Workflow、Artifact、通信和权限契约。

当前 Python 代码是用于验证领域语义、安全边界和测试意图的参考实现，不是未来生产系统必须保持的内部 API，也不能据此推导前端、控制面、沙盒代理和生产存储都继续使用 Python。Python 3.14+ 仍是所有 Python 组件的最低版本，但不是全平台唯一语言要求。

技术选择按以下顺序判断：

1. 是否符合核心纲领中的状态权威、安全边界、可替换性和资产迁移要求。
2. 是否适合该组件的并发模型、延迟、资源占用、故障方式和部署位置。
3. 是否有成熟的官方协议、驱动、可观测性、安全更新和长期维护能力。
4. 团队是否容易招聘、学习、调试、升级和在企业环境运维。
5. 流行度只作为生态成熟度和人才供给的参考，不能覆盖前四项。

不得因为技术不同就把一个能力域拆碎，也不得因为追求单语言而把不适合的职责塞入同一运行时。**能力域是业务与经验边界；进程、容器、语言和数据库只是实现与部署边界。**

### 目标技术栈

| 层次 | 目标技术 | 负责内容 | 关键边界 |
| --- | --- | --- | --- |
| Web 用户端与管理端 | TypeScript、React、Vite | 普通用户工作台、管理端、架构验收台、可访问组件和浏览器端状态 | 只发 Command/Query；不拥有 Workflow、权限和任务事实；不因 SSR 引入不必要的服务器中心 |
| 组织控制面与机械内核 | Go | 组织入口、身份与授权编排、通信织网、Artifact 元数据、契约路由、审计、租约和稳定控制 API | 只提供机械原语与政策执行；不能吸收 Need、Workflow、Builder、Run 的经验判断 |
| Workflow 权威与 Run 控制 | Go 能力单元 | Workflow/Task 状态机、验收、计时与恢复；Execution Grant 编排和运行回执核对 | 仍是独立能力域，不因使用 Go 就并入 Kernel；只能通过公开契约访问其他域 |
| Need、Builder 与经验智能 | Python 3.14+ 能力单元 | 模型适配、推理策略、数据处理、评测、经验候选与能力训练工具 | 模型输出始终是候选；Python 单元不能自行授权、写其他域状态或绕过 Artifact 边界 |
| 执行节点代理 | Rust | 沙盒创建、进程与容器生命周期、文件/网络/凭据/资源强制执行、清理和底层回执采集 | 只执行签名且有效的 Execution Grant；不做领域判断，不持有用户会话和长期凭据 |
| 浏览器/外部 API | HTTPS、JSON、OpenAPI、OIDC | 浏览器访问、企业身份提供方和明确批准的外部集成 | Cookie/Token 只在网关边界验证；外部 API 不暴露内部数据库模型 |
| 内部同步调用 | Protobuf + gRPC | 跨语言的短请求、查询、健康检查和受控命令入口 | 设置截止时间、取消和稳定错误码；gRPC 生成类型不得成为领域模型 |
| 异步通信与事件 | 版本化通信信封 + Schema；进程内传输起步，NATS JetStream 为首选生产适配器 | Command、Event、Handoff、Receipt、重放、持久订阅和跨进程路由 | 事务性发件箱、至少一次交付和幂等处理；NATS 不是事实来源，移除后可从权威状态恢复 |
| 事务数据 | PostgreSQL | 组织身份、权威聚合、事件日志、事务性发件箱、投影和审计索引 | 按域使用独立 Schema、角色和迁移所有权；禁止跨域直连表和共享写模型；必要时再拆实例 |
| 本地参考存储 | SQLite | 单进程开发、确定性测试、离线夹具和迁移前的参考适配器 | 不作为生产并发、集群或跨域共享数据库方案 |
| Artifact 数据平面 | S3 兼容对象存储接口 + 内容摘要 | 大型输入、产物、模型文件、资产包和证据包 | PostgreSQL 只保存元数据、版本、权利和摘要；消息不内嵌大载荷；具体对象存储可替换 |
| 临时加速 | Redis 兼容缓存，可选 | 限流、短期缓存、非权威协调辅助 | 首版不是必需项；不得保存唯一事实、权限真相、Workflow 状态或不可恢复队列 |
| 容器与沙盒 | OCI 镜像、Docker/兼容运行时；高风险执行采用 gVisor 等强化运行时 | 安装封装、能力单元部署、短生命周期执行环境 | Docker 不是企业身份也不是用户权限；对抗性代码不能只依赖普通容器隔离 |
| 单机/小型企业部署 | Docker Compose | 一套专属组织部署、网络分区、卷、密钥引用和升级编排 | 只暴露统一网关；数据、通信和执行网络默认不对局域网开放 |
| 高可用部署 | Kubernetes + Helm，条件满足后引入 | 多节点调度、滚动升级、弹性和故障域 | 不是首版前置条件；只有 Compose 已验证且出现明确 HA/规模需求时采用 |
| 可观测性 | OpenTelemetry；Prometheus/Grafana/Loki/Tempo 作为参考后端 | Trace、Metric、Log、因果关联、容量和告警 | 遥测不是业务事实；敏感内容脱敏；后端可以替换 |
| 密钥与供应链 | 企业 KMS/Vault/Docker Secrets 适配器；SBOM、镜像签名与漏洞扫描 | 密钥引用、临时凭据、构建来源和发布完整性 | 代码、镜像、消息、日志和资产包不得携带明文长期密钥 |

以上是职责和接口基线，不要求第一天同时部署全部组件。React、Go、Python 和 Rust 是有意限制的四种主要语言；未经 ADR 不增加第五种应用语言。SQL、Schema、容器配置和部署清单不计为应用语言。

### 首个生产形态，而非微服务堆叠

首个可部署版本收敛为少量镜像类型：

```text
duomit-web          TypeScript/React 静态资源
duomit-gateway      Go 组织入口、外部 API 与控制面
duomit-capability   Go 或 Python 能力单元；由清单声明 Need/Workflow/Builder/Run 身份
duomit-sandboxd     Rust 执行节点代理
postgres            权威事务存储
object-store        S3 兼容 Artifact 数据平面
nats                P8 才启用的生产通信适配器
otel-collector      可观测数据出口
```

P1—P4 仍以模块化单体、进程内传输和可执行的契约测试优先。只有能力边界已经稳定、第二实现通过替换测试，并且跨进程能够解决测量到的问题时，才把能力单元拆成独立进程或容器。镜像类型少不代表能力域合并；能力域独立性由契约、状态所有权、经验、评测和资产包证明。

### 数据、通信与契约的组合规则

- PostgreSQL 是首选生产事务数据库，但不是跨域共享模型。每个域拥有自己的表、迁移、数据库角色和访问端口；同一物理集群只是早期运维优化。
- SQLite 继续服务现有参考实现和本地测试，不再承担生产目标承诺。
- 业务载荷采用 JSON Schema 表达可扩展 Artifact 和消息内容；稳定的跨语言服务接口采用 Protobuf；浏览器与外部接口采用 OpenAPI。三者必须共享同一语义词汇和兼容性测试，禁止手工维护三套含义不同的对象。
- 事务提交与事件发布使用事务性发件箱。NATS JetStream 提供持久投递和重放，但权威事实仍在领域存储与 Artifact 中；消费者必须按 `message_id` 和业务幂等键处理至少一次交付。
- 大文件只通过内容寻址的 Artifact 引用流转；消息信封最多携带摘要、版本、访问授权和位置引用。
- 企业登录优先通过 OIDC 适配现有身份提供方；本地密码账户用于一次性 Owner 引导、开发和明确允许的离线部署，不自建另一套企业 SSO 标准。

### 沙盒技术分级

沙盒必须按风险选择隔离强度，不能把“运行在 Docker 中”当成全部安全证明：

| 风险级别 | 典型工作 | 参考实现 |
| --- | --- | --- |
| 低 | 受信任内置转换、无网络、只读固定材料 | 受限进程或普通 OCI 容器，配合非 root、只读文件系统、资源限制和 seccomp |
| 中 | 第三方工具、有限网络、临时凭据 | 独立 OCI 容器、严格网络出口、短期密钥、cgroup 和强制清理 |
| 高 | 不可信生成代码、多租户敏感数据、外部副作用 | gVisor 等强化容器沙盒；必要时升级到轻量虚拟机隔离，并要求独立节点池 |

Rust `sandboxd` 负责把 Execution Grant 翻译成运行时限制并返回实际观测结果。隔离强度、网络出口、挂载、密钥、资源预算和清理结果必须进入 Receipt；运行时选择仍是 Run 能力域基于政策作出的决定。

### 分阶段采用

| 时机 | 必须采用 | 暂不引入 |
| --- | --- | --- |
| 当前参考阶段 | Python 3.14+、SQLite、严格契约、确定性测试；开始建立 OpenAPI/JSON Schema 与多语言目录 | 不为“看起来像生产”立即重写全部代码 |
| P2 后续 | TypeScript/React/Vite 正式 Web 入口；Go 网关与 OIDC 边界的纵向替换验证 | 不继续把原生 HTML 或 Python HTTP 参考服务器扩展为生产框架 |
| P3—P4 | Go Workflow/Run 权威单元、Python Need/Builder 智能单元、Protobuf/gRPC 契约生成与替换测试 | 不按页面或函数拆微服务，不引入全局共享状态 |
| P5 | Rust `sandboxd`、OCI 执行适配器、风险分级与强化沙盒安全负例 | 不让 Docker 守护进程接口直接暴露给能力单元 |
| P8 | PostgreSQL、S3 兼容对象存储、NATS JetStream、OpenTelemetry Collector、Docker Compose 发布拓扑 | 不把 Redis、Kafka、Elasticsearch、服务网格或 Kubernetes 设为首版依赖 |
| 规模证据出现后 | Kubernetes/Helm、独立数据库实例、搜索投影或更高吞吐事件平台 | 没有容量、HA、隔离或查询证据不得引入 |

### 明确不作为技术基线

- 不使用 LangChain、LangGraph、Dify 或类似框架定义 duomiT 的 Workflow、能力域、权限和经验模型；它们只能作为可替换工具适配器。
- 不使用 Django、FastAPI 或任何 Python Web 框架承载整个生产控制面；Python API 只服务于明确的智能能力单元。
- 不因前端流行而默认引入 Next.js。当前产品是受认证的组织工作台，没有明确 SSR、内容站点和边缘渲染需求，React + Vite 的边界更小。
- 不把 Temporal、Airflow、Celery 或消息代理当作 Workflow 领域权威。未来可以增加调度适配器，但 Task、验收、经验和状态语义仍属于 duomiT Workflow。
- 不在首版引入 Kafka、Elasticsearch、Redis 集群、服务网格或 Kubernetes；只有经过测量的吞吐、搜索、缓存、HA 或运维需求才能触发 ADR。
- 不按“一个类一个服务”“一个用户一个容器”或“一个能力域一种新语言”拆分系统。

### 官方依据与复核点

本基线采用官方能力边界而不是产品宣传作为复核依据：React 官方支持 TypeScript；Vite 提供现代 Web 开发服务器和生产构建；Go 适合并发的编译型网络服务；gRPC 支持 Go、Python 和 Rust 等跨语言生成；OpenID Connect 是 OAuth 2.0 之上的可互操作身份层；PostgreSQL 提供行级安全和逻辑复制；NATS request/reply 与 JetStream 分别覆盖请求交互和持久事件；Docker Compose 用于定义多容器应用；gVisor 提供 OCI 兼容的强化隔离但仍要求完整安全架构；OpenTelemetry 为 Trace、Metric 和 Log 提供供应商中立的观测标准。

具体版本必须在进入相应阶段时由 ADR 锁定并记录支持窗口，不在纲领中永久固定版本号。相关官方入口：

- [React TypeScript 指南](https://react.dev/learn/typescript) 与 [Vite 指南](https://vite.dev/guide/)
- [Go 官方文档](https://go.dev/doc/) 与 [Rust 官方手册](https://doc.rust-lang.org/book/)
- [gRPC 介绍](https://grpc.io/docs/what-is-grpc/introduction/) 与 [OpenID Connect Core](https://openid.net/specs/openid-connect-core-1_0.html)
- [PostgreSQL 行级安全](https://www.postgresql.org/docs/current/ddl-rowsecurity.html) 与 [逻辑复制](https://www.postgresql.org/docs/current/logical-replication.html)
- [NATS request/reply](https://docs.nats.io/concepts/request-reply) 与 [JetStream](https://docs.nats.io/concepts/jetstream)
- [Docker Compose](https://docs.docker.com/compose/)、[Kubernetes 概览](https://kubernetes.io/docs/concepts/overview/) 与 [gVisor 文档](https://gvisor.dev/docs/)
- [OpenTelemetry 文档](https://opentelemetry.io/docs/what-is-opentelemetry/)

## 总体开发策略

### 纵向闭环优先

每个阶段都交付一条可运行、可观察、可失败和可恢复的纵向路径。禁止先建设大量孤立基础设施，再到最后才组合能力域。

第一个纵向闭环固定为：

```text
Owner 完成安装引导
→ 管理员邀请普通成员
→ 成员登录并提交一个边界清楚的目标
→ Need 形成目标和验收标准
→ Workflow 创建并分配 Task
→ Builder 形成可验证产物方案
→ Run 在最小授权沙盒中执行
→ 验收、关闭和形成分层经验候选
→ 导出能力域资产包并在干净组织中复现
```

这只是首个验收场景，不是系统全局固定流水线。P4 必须另外证明能力域可以重复进入、并行参与、按契约省略或在能力缺失时暂停。

在早期阶段尚未实现的部分使用确定性替身，但替身必须遵守正式契约，不能跳过权限、事件和证据。

### 模块化单体优先

首个内核使用模块化单体和确定性进程内通信，先证明领域边界、契约和恢复语义。只有在以下条件全部满足后，才能把模块拆成独立进程或服务：

- 边界测试证明模块不读取其他模块私有状态。
- 契约已有第二个独立实现或传输适配器。
- 状态所有者、幂等、超时、重试和恢复方式已经明确。
- 拆分能解决已经测量到的问题，而不是为了形成微服务外观。

### 契约先于实现

每项功能按以下顺序开发：

1. 确认所属能力域或最小运行基座。
2. 定义输入、输出、状态所有者、权限、副作用和错误语义。
3. 注册 Schema 和契约版本。
4. 编写正常、拒绝、重放、撤权和恢复测试。
5. 实现确定性参考适配器。
6. 生成工作台、事件时间线和审计可视化。
7. 接入真实模型、容器、网络或外部服务适配器。

真实外部适配器不得成为第一次验证契约的地方。

### 事实与投影分离

Workflow、Task、授权、验收、Experience 和资产权利只在各自权威聚合中提交。用户工作台、图表、通知、搜索索引和统计面板都是可重建投影。

任何 UI 开发都必须满足：

- 删除投影数据库不会删除业务事实。
- 重建投影得到相同语义结果。
- UI 只发送 Command 和 Query，不直接写权威表。
- 截图显示的状态可以追溯到 Event、Receipt 和 Artifact。

### 自动化开发约束

未来自动开发代理只能领取边界清楚的任务。每个自动化任务必须附带：

```text
所属阶段和工作包
影响的产品公理
所属能力域或最小基座
允许修改的模块
禁止修改的模块
输入和输出契约版本
必须保持的核心不变量
必须新增或更新的测试
必须生成的可视化证据
停止条件和回滚方式
```

自动化代理不得自行新增能力域、放宽权限、改变资产所有权、引入共享数据库、跳过阶段门禁或把实验实现标记为正式能力。

## 目标代码结构

新内核逐步迁移到以下多语言逻辑结构。目录迁移按阶段进行，不执行一次性大规模改名；现有 `src/duomit/` 在完成对应契约与替换测试前保留为 Python 参考实现。

```text
apps/
  web/                         # TypeScript + React + Vite
services/
  gateway/                     # Go：外部入口与组织控制面
  kernel/                      # Go：机械内核，不含领域经验
capabilities/
  need/                        # Python 智能单元、契约与评测
  workflow/                    # Go 权威单元、契约与评测
  builder/                     # Python 智能单元、契约与评测
  run/                         # Go 控制单元、契约与评测
agents/
  sandboxd/                    # Rust：执行节点代理
contracts/
  openapi/                     # 浏览器与外部 API
  proto/                       # 跨语言内部服务
  jsonschema/                  # 消息、Artifact 与可扩展业务载荷
  compatibility/              # 版本兼容与跨语言一致性夹具
sdk/
  go/
  python/
  typescript/
deploy/
  compose/
  helm/                        # 达到引入条件后启用
tools/
  visual/
  contract/
tests/
  conformance/                 # 所有实现必须通过的能力与传输契约
  integration/
  security/
  visual/
legacy/
  python-reference/            # 完成迁移后再移动；当前仍位于 src/duomit
```

语言不同不改变依赖方向。每个能力域内部仍按以下方向组织：

```text
Adapters → Application → Domain → Kernel contracts
```

能力域不能导入其他能力域的内部模型和存储。跨域协作只能使用 `contracts/` 中的公开能力契约、Artifact 引用和通信信封。Kernel 不能导入任何能力域，也不能包含会根据业务历史学习的选择逻辑。生成的 SDK 只负责序列化、认证上下文和错误映射，不得复制领域判断。

## 防偏离治理机制

### 需求追踪矩阵

建立 `docs/TRACEABILITY.zh-CN.md`，每条核心公理和不变量都映射到：

- 负责模块
- 权威状态所有者
- 契约和 Schema
- 正常测试
- 安全负例
- 故障恢复测试
- 可视化场景
- 首次通过的里程碑

任何公理没有测试映射，或任何核心模块无法说明对应公理时，阶段门禁失败。

### 开发任务模板

每个 Issue 或自动开发任务必须回答：

1. 解决什么组织问题，不解决什么问题？
2. 属于哪个能力域或最小运行基座？
3. 哪个对象拥有事实和状态转换权？
4. 使用哪些 `organization_id`、`workflow_id`、`task_id`、`membership_id` 或 `run_id`？
5. 需要什么权限，可能产生什么副作用？
6. 模块被移除后如何替换、降级、暂停或迁移？
7. 哪些测试证明正常、拒绝、重放、撤权和恢复？
8. 哪些可视化证据让人能够检查实际行为？
9. 是否修改契约、公理或阶段范围？若是，ADR 在哪里？

### 合并门禁

每个进入主干的变更必须通过：

- 受影响技术栈的全量单元和集成测试；Python 组件必须在 3.14+ 验证
- TypeScript 类型检查与前端单元/浏览器测试，Go 与 Rust 的格式、静态分析和测试
- Protobuf、OpenAPI、JSON Schema 的生成结果一致性和跨语言契约测试
- 架构依赖和禁止导入检查
- Schema 向后兼容和版本递增检查
- 核心不变量与跨组织安全负例
- 确定性重放和幂等检查
- 受影响场景的视觉回归检查
- 文档、ADR 和追踪矩阵检查
- 阶段证据清单完整性检查

不允许通过删除断言、扩大快照容差、隐藏错误、跳过测试或更新截图基线来绕过失败。视觉基线变化必须同时说明对应的业务事件和设计理由。

### 完成定义

一项工作只有同时满足以下条件才算完成：

- 领域归属和状态权威清楚。
- 契约、Schema、错误码和版本已经确定。
- 正常路径、拒绝路径和恢复路径均有自动化测试。
- 组织、成员、工作流、Task 和运行范围经过负例验证。
- UI 或投影没有取得业务写入权。
- 可视化场景已生成并经过人工检查。
- 审计事件、Artifact、Receipt 和因果链可以追溯。
- 相关指南、ADR、追踪矩阵和阶段证据已经更新。

## 测试与证据策略

### 自动化测试层次

| 层次 | 目标 | 典型内容 |
| --- | --- | --- |
| 契约测试 | 保证字段、类型、版本和兼容性 | Schema、信封、Artifact、错误码、摘要与签名 |
| 领域单元测试 | 保证单个聚合的规则 | Workflow、Task、Experience、能力版本状态机 |
| 权限负例 | 证明越权确实失败 | 跨组织、跨成员、撤权、过期、伪造上下文、对象 ID 猜测 |
| 持久化测试 | 保证状态重启后仍正确 | SQLite 参考适配器、PostgreSQL 生产适配器、迁移、追加事件、投影重建与域间访问拒绝 |
| 通信测试 | 保证交付和恢复语义 | 重复、乱序、过期、背压、隔离队列、回执 |
| 跨域契约测试 | 保证能力域只通过公开契约协作 | 重入、并行、省略某域、无兼容能力时暂停 |
| 运行安全测试 | 保证执行权限最小化 | Execution Grant、文件、网络、密钥、预算和清理 |
| 故障注入测试 | 保证模块退出后可恢复 | 租约失效、进程退出、外部成功未知、存储中断 |
| 迁移复现测试 | 保证能力资产能够独立复现 | 导出、清理、签名、干净组织导入和评测 |
| 视觉回归测试 | 让人检查结构、状态和异常是否符合设计 | 工作台、时间线、能力图、授权图、恢复过程和资产报告 |

自动化断言和可视化证据必须成对出现。截图不能证明权限安全，测试日志也不能证明人能理解系统实际发生了什么。

### 架构验收台

第一阶段建设一个只读架构验收台。它消费确定性场景产生的事件、Artifact 元数据、Receipt 和投影，不直接连接领域私有数据库，不提供绕过 Command 的写操作。

验收台至少包含：

1. 组织、Principal、Membership、角色和会话关系图。
2. Workflow 与 Task 状态时间线。
3. 能力域联邦、契约版本和模块健康图。
4. Command、Event、Handoff、Receipt 的因果通信图。
5. Execution Grant 与沙盒实际权限对照图。
6. 域内经验、跨域经验和企业级经验证据血缘图。
7. 能力资产导出、清理、签名、导入和复现报告。
8. 模块退出、租约接管、暂停、降级和恢复时间线。

验收台是测试和审计适配器，不是产品中心。删除验收台不得影响 Workflow 继续运行。

### 视觉回归系统

视觉测试使用确定性场景夹具生成只读 HTML 和 SVG 视图，并使用固定浏览器环境生成截图。浏览器自动化固定放在独立的开发工具目录 `tools/visual/`，使用锁定版本的 Playwright 和 Chromium；它只读取阶段证据和测试夹具，不导入领域私有模块，也不进入 duomiT 核心运行时依赖。

目录约定：

```text
tests/visual/scenarios/       场景输入和预期语义
tests/visual/baselines/       经过审核的基线截图
tests/visual/assertions/      与截图配套的结构和可访问性断言
tools/visual/                 锁定版本的截图和差异工具
build/visual-report/          当前运行差异和人工审阅页面
build/stage-evidence/         按阶段生成的证据包
```

视觉环境必须固定：

- 浏览器和渲染引擎版本
- 视口尺寸与设备像素比
- 字体、语言和时区
- 时钟、随机种子和对象 ID
- 测试数据、排序和分页
- 动画关闭或使用确定性时间
- 敏感值使用固定脱敏占位符

基线截图进入版本控制。固定环境中的像素差异默认严格失败；只有可证明来自跨平台字体或抗锯齿的区域才允许使用显式遮罩，不能通过扩大误差阈值隐藏布局变化。每个场景还必须检查标题、关键文本、状态标签、焦点顺序、颜色对比、溢出和窄视口布局。

每个视觉场景至少生成：

- 正常完成视图
- 权限拒绝或输入无效视图
- 失败、暂停或恢复视图
- 事件与因果时间线
- 权限或 Execution Grant 摘要
- 机器断言结果和截图差异报告

### 阶段证据包

每个阶段生成一个不可混淆的证据目录，至少包含：

```text
manifest.json
test-results.json
contract-versions.json
architecture-dependencies.json
invariant-results.json
scenario-events.jsonl
scenario-artifacts.json
visual-index.html
screenshots/
failure-injection-results.json
known-limitations.md
```

`manifest.json` 必须记录代码版本、所有参与构建的语言/编译器/包管理器版本、容器基础镜像摘要、操作系统、测试命令、场景版本、Schema 摘要和生成时间。阶段验收只接受由同一代码版本和同一锁定工具链生成的完整证据包。

## 阶段总览

```mermaid
flowchart LR
    P0[P0 基线与治理] --> P1[P1 最小运行基座]
    P1 --> P2[P2 组织身份与用户入口]
    P2 --> P3[P3 Workflow Task 与工作台]
    P3 --> P4[P4 四能力域纵向闭环]
    P4 --> P5[P5 Run 与执行沙盒]
    P5 --> P6[P6 经验与能力成长]
    P6 --> P7[P7 迁移与资产化]
    P7 --> P8[P8 故障恢复与部署验收]
```

阶段按门禁推进，不按日期强行推进。下表中的迭代数量仅表示相对工作量，一个迭代的实际时长由团队能力决定。

| 阶段 | 参考迭代 | 核心结果 | 必须通过的视觉门禁 |
| --- | --- | --- | --- |
| P0 | 1 | 可重复开发基线和追踪机制 | 当前与目标架构图、测试基线报告 |
| P1 | 2 | 最小无经验运行基座和进程内通信 | 消息因果图、依赖边界图、事件重放图 |
| P2 | 2 | 组织身份、成员、会话和用户入口 | 安装、邀请、登录、撤权和越权拒绝旅程 |
| P3 | 2 | Workflow、Task、Command 和工作台投影 | 用户工作台、Task 状态机和投影重建 |
| P4 | 3 | 四个独立能力域完成真实跨域目标 | 能力域联邦图、重入并行和省略域场景 |
| P5 | 3 | Execution Grant 和真实隔离运行 | 沙盒权限对照、拒绝、故障与清理过程 |
| P6 | 3 | 分层经验和能力版本成长 | 证据血缘、评测对比、回归与回滚 |
| P7 | 2 | 能力域资产包和企业 Builder 迁移 | 导出清理、签名、导入和复现报告 |
| P8 | 2 | 可部署、可恢复的首个版本 | 模块退出、备份恢复、传输替换和审计总览 |

## P0 基线与治理

### 目标

建立所有后续阶段都依赖的可重复环境、迁移清单、决策记录和证据框架。此阶段不开发新产品功能。

### 工作包

- 固定 Python 3.14 为 Python 参考实现及未来 Python 能力单元的最低支持版本；不再为 Python 3.11—3.13 保留兼容承诺。
- 建立多语言工具链清单、版本锁和跨平台统一测试入口；各测试命令必须拒绝不受支持的解释器、编译器或包管理器版本。
- 将 Tk 等旧桌面适配器依赖声明为可选环境能力；其缺失不得阻止核心内核、契约和领域测试收集与运行。
- 在支持环境中建立全量测试基线，区分真实失败、环境限制和已知缺口。
- 建立现有模块迁移清单、核心公理追踪矩阵和 ADR 模板。
- 创建目标包结构和导入边界检查，但暂不批量移动实现。
- 创建阶段证据包生成器和只读架构验收台空壳。
- 为每项已有测试标记所属公理、领域和阶段，不删除有价值的安全负例。

### 自动化验收

- 统一命令可以在干净环境安装并运行全部测试。
- 测试报告记录准确解释器和环境信息。
- HTTP 测试在允许回环端口的环境运行；受限环境使用明确跳过原因，不能伪装通过。
- 架构边界检查能识别 Kernel 反向依赖 Adapter、能力域读取其他域内部模块等违规。
- 追踪矩阵能检测没有测试或没有负责人映射的核心不变量。

### 可视化验收

- 当前模块与目标归属对照图。
- 当前测试覆盖到核心公理的矩阵热图。
- 一次完整测试的阶段证据索引页。
- 一个故意制造的边界违规必须在依赖图中清楚标红，并被自动门禁拒绝。

### 退出门禁

P0 只有在支持环境全量测试有明确结论、迁移清单完成、证据包可以重复生成时结束。任何解释器漂移、环境依赖未声明或测试结果无法复现都会阻止进入 P1。

## P1 最小运行基座

### 目标

建立不包含业务判断和学习能力的机械内核，为后续能力域提供稳定原语。

### 工作包

- 以现有 Python 实现作为契约对照，逐步建立 Go 机械内核；迁移按纵向场景进行，不做一次性重写。
- 全局标识、UTC 时钟、内容摘要、不可变引用和安全错误。
- Command、Event、Query、Reply、Handoff、Receipt 基础信封。
- Schema 注册、兼容性检查和版本协商。
- Artifact 内容寻址、版本固定和授权引用。
- 追加式事件、事务性发件箱、幂等、状态版本和重放。
- 确定性进程内通信织网、范围通道、优先级、截止时间和隔离队列。
- 存储、时钟、加密、传输和审计端口。
- 第一版架构验收台：消息时间线、事件重放和依赖图。

### 自动化验收

- 重复 Command 不产生重复业务效果。
- Event 重放得到相同状态摘要。
- Schema 不兼容、消息过期、乱序、伪造范围和未知类型被稳定拒绝。
- 通信织网实现可以替换为测试双，不改变领域契约。
- Kernel 不包含 Need、Workflow、Builder 或 Run 的业务判断。

### 可视化验收

- 同一 Command 到 Receipt 的完整因果链。
- 重复、乱序和过期消息在时间线中的不同处理结果。
- 隔离队列、背压和恢复状态。
- 依赖图中 Kernel 位于最底层且没有反向依赖。

### 退出门禁

第二个独立通信测试适配器能通过同一契约套件；删除任一投影后可从事件重建；没有任何领域智能进入 Kernel。真实跨进程传输在 P8 验证，不在 P1 提前引入消息中间件。

## P2 组织身份与用户入口

### 目标

完成专属单组织部署中的首次安装、成员加入、普通用户登录、管理权分离和撤权闭环。

### 当前实现进度

2026 年 11 月 25 日完成首个 P2 增量：一次性 Owner Bootstrap、Principal 凭据、Organization Membership、组织级 Role Binding、统一管理员与普通成员登录、短期 Access Session、CSRF 保护、退出、成员暂停、旧会话即时失效、登录失败临时锁定、追加式身份审计，以及管理员与普通成员两种授权视图。2026 年 11 月 26 日完成第二个增量：管理员生成限时一次性邀请、成员自行设置密码、邀请 Token 只保存摘要、重复与过期激活拒绝、邀请审计与投影，以及统一浅色 Web 入口。同日完成第三个增量：邀请撤销与重新签发、旧邀请永久失效、账户摘要、成员自助修改密码、密码变更后全设备会话即时撤销，以及对应的审计证据和账户安全界面；第四个增量增加本人会话清单、当前会话识别、其他设备会话单独撤销、客户端类型最小化记录和会话撤销审计；第五个增量增加短期会话安全续期，同时轮换 Access 与 CSRF 凭据、撤销旧会话，并以登录后 8 小时为不可延长的重新认证上限。该实现使用依赖无关的 SQLite 参考适配器和本地 HTTP 可视化验证入口。

本增量不代表 P2 完成，也不是生产技术栈承诺。受签名设备注册与设备信任、空闲超时政策、忘记密码与恢复流程、企业 OIDC/SSO、Deployment Operator、Auditor、作用域角色管理、组织签名身份、审计查询界面和生产网关加固仍属于后续工作；后续纵向增量使用 TypeScript/React/Vite 建立正式 Web 入口，并用 Go 网关与 PostgreSQL 适配器验证同一身份契约。在这些项目通过自动化、替换和可视化门禁前，不得宣布身份阶段完成。

### 工作包

- Deployment、Organization、组织签名身份和一次性 Bootstrap。
- Principal、Membership、Role Binding、设备和 Access Session。
- 普通用户网关与管理网关的独立授权策略。
- 邀请、激活、登录、组织选择、会话续期、退出、暂停和撤权。
- Deployment Operator、Owner、Identity Administrator、Auditor 和 Member 基础角色。
- 工作台外壳和用户身份范围通信，不实现正式 Task 写入。
- 登录、角色、撤权和审计查询投影。
- OIDC 企业身份适配、OpenAPI 外部契约、Go 网关和 TypeScript Web 入口；本地账户继续作为 Bootstrap/离线部署适配器。

### 自动化验收

- 初始化入口只能成功一次，恢复备份或更换地址不能重置所有权。
- 登录成功但没有有效 Membership 的 Principal 不能进入组织。
- Membership 暂停或撤销后旧会话立即失效。
- Deployment Operator 不自动获得组织业务权限。
- 对象 ID、局域网位置和部署地址都不能形成授权。
- 同一 Principal 在不同组织的角色互不继承。
- 成员只能列出和撤销自己的会话；会话清单不得包含 Access Token、CSRF Token 或其他成员信息。
- 单独撤销其他设备不影响当前会话，撤销当前会话必须清除浏览器凭据并回到登录入口。
- 会话续期必须同时轮换 Access Token 与 CSRF Token；旧 Token 立即失效，连续续期不能绕过绝对重新认证期限。

### 可视化验收

- Owner 初始化、管理员邀请、成员激活和首次登录完整旅程。
- 普通成员访问管理端时的拒绝视图和审计事件。
- Membership 撤销前后会话、角色和可见范围对照。
- 组织、成员、角色、设备和会话关系图。
- 桌面与手机宽度下的账户安全、当前会话标记和其他设备退出旅程。

### 退出门禁

两个权限不同的成员使用同一部署时，只能看到各自授权范围；撤权在 UI、API、投影和审计四个层面表现一致。

## P3 Workflow Task 与工作台

### 目标

让普通用户通过工作台参与真正属于 Workflow 的 Task，消除顶级个人 Task 和界面直接写状态的路径。

### 当前实现进度

截至 2026 年 11 月 27 日，P3 已完成两个连续纵向增量。普通成员不能直接启动正式 Workflow；管理员通过 `StartWorkflow` 语义原子创建 Workflow 与首个 Task，Task 在存储和公开契约中都必须携带 `workflow_id`。负责人工作台只投影当前 Membership 的 Workflow Task，所有 Task Command 使用修订号拒绝重复或过期操作，并为每个被接受的 Command 追加按流内序号排序的 Workflow 事件。Workflow 模块不查询身份模块私有表，只通过公开的“有效 Membership”与“最小成员引用”能力端口确认负责人资格并显示必要信息。

第二个增量把最小责任与验收闭环接入管理员入口和成员工作台：

- 新增 `DeclineAssignment`（必须附原因）、`SubmitTaskResult`、`VerifyTaskResult`（通过或附说明退回返工）和管理员 `ReassignTask`；`SUBMITTED` 只能经由非提交人的管理员验收才能成为 `COMPLETED`，Workflow 内全部 Task 完成后 Workflow 自动完成。
- 已接受但负责人 Membership 被暂停或移除的 Task 可由管理员重新分配；负责人仍有效时已接受的 Task 不能被直接夺走，交接流程留待后续增量。
- 管理员入口新增独立的“Workflow 管理”页面：启动 Workflow、组织级 Workflow 投影、待验收与需要重新分配的计数、通过/退回返工与重新分配操作；成员工作台按状态提供接受、拒绝、提交结果和返工后重新提交。
- Workflow 事件只对管理员和该 Workflow 的参与者可见；HTTP 写入全部要求有效会话与 CSRF，修订冲突返回 409，无效分配返回 422。
- 首个切片创建的 SQLite 数据库以追加列方式迁移。

上述两个增量仍不代表 P3 完成。目标草稿与组织目标 Artifact、多 Task Workflow、候选接收者与验收者角色、`ReportTaskProgress`、`RequestTaskSupport`、`SubmitTaskArtifact`、`RequestTaskHandoff`、取消请求、投影删除后从事件重建、独立的 Workflow 管理角色（当前暂由 Owner 与身份管理员承担）以及旧顶级 Task 路径的阻断仍属于后续工作。

#### 2026-11-26 逻辑对齐后的 P3 后续切片规划与进度

经产品逻辑复盘，后续 P3 开发明确把 `Identity Administrator` 与业务项目分发解耦，引入轻量组织层级、双模式工作流草案（含员工从 0 搭建 + AI 节点设计辅助）和分层可视化项目管理平台，按以下三个切片增量落地：

1. **切片 A（已完成，2026-11-27）——组织层级与双模式草案提审**：新增 `workflow_governance.py` 建立轻量组织单元与 `Unit Lead` 角色；放开单元成员创建工作流草案（`manual` / `ai_assisted`）并提交独立业务审核（批准并幂等实例化 / 退回修改 / 拒绝）；`Identity Administrator` 与业务工作流权限完全解耦；`WorkflowLifecycleStore` 与 `WorkflowGovernanceStore` 均只通过公开 Membership 能力端口交互，不读对方或身份私有表。
2. **切片 B（已完成，2026-11-27）——母子工作流与分层项目管理平台**：在 `workflow_lifecycle.py` 中支持 `parent_workflow_id` 与 `unit_id` 的母子工作流嵌套，以及严格的基于已验收事实的逐级向上汇总（子工作流未通过验收时母工作流不得完成，未验收的 `submitted` 不计入完成进度）；新增可删除后从 `workflow_events` 完整重建的 `workflow_project_projections` 与 `workflow_workbench_projections`；通过 `GET /api/projects`、`POST /api/projects/rebuild` 与前端“项目管理”页面提供高层组合总览（默认折叠明细、支持下钻与事件重建）、中层单元项目树（按 `Unit Lead` 作用域隔离并支持直接验收）与一线成员参与项目视图。
3. **切片 C（内核与 API 已完成，2026-11-27；画布 UI 延后至功能完备后统一规划）——多节点 DAG 草案、AI 节点辅助、交接/进度/取消命令与经验信号**：
   - `workflow_lifecycle.py` 新增有向无环图校验 `validate_dag_nodes`、`executor_type`（`human` / `agent` / `tool`）、多 Task 依赖阻塞与上游独立验收后自动解锁（`blocked` → `offered`），以及 `report_task_progress`、`request_task_handoff` / `respond_task_handoff`（接收确认前不释放原责任）和 `cancel_workflow`（级联取消并同步回母工作流），所有新事件均可完整重建投影。
   - `workflow_governance.py` 支持多节点 DAG 草案、纯建议态的 `advise_draft_nodes`（从 0 搭建骨架建议、验收标准缺失与高风险提示、绝不静默改写）以及记录人工修改 Diff 与从 0 自建样本的 `list_experience_signals`。
   - HTTP 层接入 `/api/tasks/progress`、`/api/tasks/handoff/request`、`/api/tasks/handoff/respond`、`/api/workflows/cancel`、`/api/governance/drafts/advise` 与 `/api/governance/experience-signals`。
4. **P3 退出门禁收尾（已完成，2026-11-27）**：
   - 新增 `SubmitTaskArtifact`（内容哈希不可变产物 + 严格可见性隔离，非参与/管理成员即使知道 `task_id` 也返回 404）与 `RequestTaskSupport`（不释放原责任，事件可重建）。
   - `LocalWorkspace.create_task` 默认阻断脱离 Workflow 的顶级个人 Task 创建（返回 `WORKFLOW_REQUIRED`），并通过 [test_workspace.py](file:///Users/wqq/Desktop/Liyx/duomit/tests/test_workspace.py) 自动化测试验证。
   - 至此 P3 阶段核心领域内核、全套 Task/Workflow Command、母子工作流汇总、事件投影重建与旧顶级 Task 阻断均已通过自动化验收，可进入 **P4 四能力域纵向闭环**（正式 Web 看板与画布 UI 待核心功能完备后统一规划）。

### 工作包

- 轻量组织单元/汇报作用域与 `Unit / Project Lead` 作用域权限（将业务分发与 `Identity Administrator` 解耦）。
- 目标草稿、组织目标 Artifact、双模式工作流草案（AI 生成微调 / 员工从 0 搭建 + AI 节点辅助）与上级审核流转。
- 母子 Workflow 聚合、版本、租约、检查点、向下细化、基于验收的向上汇总、终止和恢复状态。
- Task 分配、执行者类型（人 / Agent / 工具）、候选接收者、参与者、验收者、可见性和权限范围。
- `AcceptAssignment`、`DeclineAssignment`、`ReportTaskProgress`、`RequestTaskSupport`、`SubmitTaskArtifact`、`RequestTaskHandoff`、`SubmitTaskResult`、`VerifyTaskResult` 和取消请求。
- 分层可视化项目管理平台与用户工作台（高层组合汇总 / 中层项目树与审批台 / 一线任务与草案工作台）。
- 轻量可视化工作流草案画布（拖拽、连线、AI 节点建议、审核批注与修改 Diff 记录）。
- 投影重建、成员退出后的责任接管和历史归因。
- 将现有 Project 降为分层查询视图，将现有顶级 Task 迁移为 Workflow 内对象。

### 自动化验收

- 不存在没有 `organization_id` 和 `workflow_id` 的正式 Task。
- Workflow 模块只能通过公开 Membership 能力端口确认负责人，不得直接查询身份模块私有表。
- `Identity Administrator` 不因身份管理角色自动获得业务工作流分发或审批权。
- 普通成员可以创建工作流草案（含从 0 搭建），但未经上级/策略批准不得直接进入运行态。
- 客户端不能直接把 Task 改为完成；`SUBMITTED` 必须经过独立验收才能成为 `COMPLETED`。
- 子工作流未通过验收时，母工作流与高层项目汇总不得显示为已完成。
- 不同层级角色查询项目管理平台时，只能看到其作用域允许的内容与聚合层级。
- Task 交接在接收确认和权威提交前不释放原责任。
- 删除工作台与项目管理平台投影后可从事件完整重建。
- 用户离开后组织资产保留，未完成责任进入重新分配或暂停。

### 可视化验收

- 成员从 0 搭建工作流草案（含 AI 节点辅助建议）→ 提交上级审核 → 批准实例化为运行 Workflow 的完整旅程。
- 高层、中层负责人、一线成员三个层级在项目管理平台中看到的不同汇总视图与下钻边界。
- 两个成员的工作台差异和同一任务的不同可见内容。
- Task 正常、拒绝、阻塞、交接、返工、验收和取消时间线。
- 删除并重建工作台与项目管理投影前后的截图和语义摘要一致。

### 退出门禁

普通成员只能通过 Command 改变 Workflow 内 Task；工作台、搜索和通知全部可删除重建；旧的顶级 Task 路径已被测试阻断。

## P4 四能力域纵向闭环

### 目标

建立四个真正独立的能力域外壳，并让它们通过契约完成一个真实目标，而不是把旧固定链改名。

### 当前实现进度

2026 年 12 月 1 日完成 **P4 切片 1（四能力域联邦与 AgentExperience 端口）**：

- 新增 [ADR-0002](./adr/0002-agent-experience-integration.zh-CN.md) 固化 `AgentExperience` 集成边界：按 `(organization_id, domain)` 隔离经验命名空间、内核零第三方依赖、完成 ≠ 成功、外部 `.exp` 包挂载默认进入隔离区（`quarantined`）。
- 新增 `src/duomit/experience_port.py`：提供 `ExperiencePort` 契约、零依赖 SQLite 参考实现 `ReferenceExperienceStore`（含 `candidate → validated → active` 生命周期、隔离、`ABSTAINED` 与带 SHA-256 校验的 `.exp` 导出/挂载）以及可选桥接器 `AgentExperienceAdapter`。
- 新增 `src/duomit/capability_domains.py`：建立 `NeedDomain`（`need/clarify@1`）、`WorkflowDomain`（`workflow/design@1`）、`BuilderDomain`（由 Build 正式更名重构，`builder/assemble@1`）与模拟 `RunDomain`（`run/execute@1`）四个独立能力域外壳、`CapabilityFederation` 契约发现注册表、`CrossDomainCoordinator`（原生支持重入、同阶段并行、合法省略、缺失兼容能力时安全暂停与注册后从检查点恢复、以及替换能力单元不改语义），以及与 `BuilderDomain` 明确区分的 `EnterpriseBuilderView`。
- 自动化测试 `tests/test_experience_port.py` 与 `tests/test_capability_domains.py` 已覆盖 P4 全部 7 项核心验收场景。

后续 P4 切片将继续把 P3 人工草案修改 Diff 与独立验收证据自动接入四域 `ExperiencePort`，并补充 Go/Python 跨语言契约夹具。

同日继续完成 **P4 切片 2 与切片 3（P4 领域退出门禁收尾）**：

- 新增 `src/duomit/experience_bridge.py`：把 P3 独立任务验收结果（`approve` 生成候选策略增量、`rework` 仅记录负向反馈不生成候选）与已实例化草案的人工修改 `edit_diff` 幂等回流到 `ExperiencePort`。
- HTTP 层（`src/duomit/access_server.py`）接入完整联邦与经验生命周期 API：`GET /api/federation`、`POST /api/federation/execute`、`POST /api/experiences/sync-signals`、`GET /api/experiences/<domain>`、`POST /api/experiences/{validate,activate,quarantine,export,mount}`，严格限制仅组织所有者可治理，身份管理员与普通成员访问返回 `403 FORBIDDEN`。
- 新增跨语言公开契约 `protos/duomit/capability/v1/capability.proto` 与 `src/duomit/capability_contracts.py`（含公开输入/输出契约校验、通用提供方一致性套件 `run_provider_conformance_suite` 以及第二套完全独立的兼容四域实现 `NeedDomainStrictV1` / `WorkflowDomainParallelV1` / `BuilderDomainModularV1` / `RunDomainAuditedV1`），通过自动化测试证明同一企业目标可由至少两套不同兼容模块组合完成，达成 **P4 领域退出门禁**（Go 权威服务物理进程化与前端可视化面板按整体节奏后续推进，内核现可进入 **P5 Run 与执行沙盒**）。

### 工作包

- 为 Need、Workflow、Builder、Run 分别建立标识、状态、契约、事件、评测接口、经验候选和版本边界。
- 以 Go 实现 Workflow 权威与 Run 控制单元，以 Python 3.14+ 实现首个 Need、Builder 和经验智能单元；语言差异必须被公开契约完全封装。
- 迁移现有 Need、Workflow、Build、Run 规格中的有效验证逻辑。
- 将 Build 正式更名并重构为 Builder 能力域。
- 建立能力发现和契约匹配，Workflow 表达所需能力而不是固定模块名称。
- 支持同一能力域重复进入、能力域并行、按契约省略某域以及无能力时可恢复暂停。
- 完成第一个确定性企业目标，先使用模拟 Run，不产生真实危险副作用。
- 记录每个能力域的独立输入、输出、证据和经验候选。

### 自动化验收

- 四个能力域可以独立启动契约测试和评测夹具。
- 任一能力域不能读取其他域私有状态。
- 至少一个场景重复调用 Need 或 Workflow。
- 至少一个场景并行调用两个能力单元。
- 至少一个场景合法省略某个能力域。
- 缺少兼容能力时 Workflow 安全暂停而不是伪造成功。
- 替换能力单元不改变 Workflow 核心语义。

### 可视化验收

- 能力域联邦、能力契约、版本和模块实例图。
- 正常跨域、重复进入、并行、省略和暂停五种场景对照。
- 每个域的输入、输出、证据和经验候选面板。
- 明确显示企业 Builder 与 Builder 能力域是不同对象。

### 退出门禁

四域分别拥有独立状态和证据；不存在中央函数持有全部领域判断；同一目标能够通过至少两种兼容模块组合完成。

## P5 Run 与执行沙盒

### 目标

把模拟执行升级为由组织政策批准、Run 签发最小 Execution Grant、沙盒受控执行和副作用可核对的真实运行。

### 当前实现进度

2026 年 12 月 1 日完成 **P5 参考内核与双沙盒适配器切片**（`src/duomit/execution_sandbox.py`、`tests/test_execution_sandbox.py`）：

- 建立最小权限 `ExecutionGrant` 契约（有效期、即时撤销、Artifact 显式只读白名单、网络默认拒绝与目标白名单、工具/短期密钥白名单、副作用预算与时长限制、外部副作用 `idempotency_key`），在契约层严禁注入 `duomit_access`、`access_token`、`csrf_token` 等会话或完整 Membership 凭据。
- 实现 `SimulatedSandboxAdapter`（确定性模拟沙盒）与 `IsolatedDirectorySandboxAdapter`（临时目录只读输入 `0444`、路径逃逸拦截、退出自动清理且保留不可变 `ExecutionReceipt` 与产物 SHA-256 摘要）两个可替换适配器，并通过统一的 `run_sandbox_adapter_conformance` 契约一致性测试。
- 实现 `ExecutionGrantStore` 权威账本：执行前实时复核主体 Membership 活性（成员被暂停/撤销后未开始 Grant 立即失效）；外部副作用回执丢失时进入 `reconciliation_required` 并阻断盲目重试，经 `reconcile_grant` 对账后自动幂等去重；同步实现 `SandboxRunDomain`（`run/execute@1`）与 HTTP API（`POST /api/runs/grants`、`/grants/revoke`、`/execute`、`/reconcile`、`GET /api/runs/receipts/<grant_id>`）。

后续生产化工作仍包含 Rust `sandboxd` 进程代理与 OCI / gVisor 容器运行时适配器（复用同一 `SandboxAdapter` 契约与安全负例测试）。

---

## 2026-12-01 架构回顾与实质化整改计划（R1–R4）

### 回顾性审计结论

截至 2026 年 12 月 1 日（P2–P5 参考内核完成，242 项测试通过），对照[核心框架与开发纲领](./CORE_FRAMEWORK.zh-CN.md)和[ADR-0001](./adr/0001-controlled-polyglot-stack.zh-CN.md)复盘，识别出以下核心落差：

| 范围 | 当前状态 | 问题与偏离 |
| --- | --- | --- |
| P2 组织身份 | 本地登录、邀请、会话、撤权闭环完成 | 尚非生产身份系统（缺 OIDC/SSO、设备信任、TLS 网关） |
| P3 组织与 Workflow | 层级、草案审批、DAG、验收、事件重建、母子汇总完整 | 前端未呈现 DAG 与双模式画布；`executor_type="agent"` 任务尚未自动触发 P4/P5 实质执行 |
| P4 能力域联邦 | 四域契约、替换、暂停、经验生命周期和 HTTP 已实现 | 仍是同进程 Python 占位，未接入真实 Tool/MCP/Skill/Agent 编排，也未接真实 LLM 与 `AgentExperience` 运行时 |
| P5 Execution Grant | 授权、撤销、回执、幂等与对账账本完整 | `IsolatedDirectorySandboxAdapter` 只是临时目录校验，不是 OS/容器级安全沙盒，尚未执行真实隔离工作负载 |
| 产品界面 | 单文件 `access.html` 风格统一 | P4/P5 无操作与证据界面，P3 高级能力未显露，单文件已逼近可维护上限 |
| 部署与生产 | 纯 Python + SQLite + 原生 HTML | 尚未落地 Docker Compose、PostgreSQL、React/Vite、Go 控制面与 Rust `sandboxd` |

**核心整改原则**：暂停继续在 Python 单体中堆砌新的抽象概念验证模块，转入 **R1–R4 实质化整改**——让“领导下达任务 → 员工启动 duomiT → Need 定约束 → Workflow 编排 MCP/Skill/Agent → Builder 实质生产 → Run 测试交付并触发下游部门（如采购对接厂家）→ 沉淀经验”成为真正可跑通、可隔离、可操作的活系统。

### 整改路线（R1–R4）

1. **R1：Tool / MCP / Skill / Agent 注册目录 + Builder 实质生产 + Run 跨部门交付流转（打通 P3 → P4 → P5 真实业务闭环）**
   - 建立受控的 `Tool / MCP / Skill / Agent` 能力目录（如文档/代码生成、CAD/SolidWorks MCP 适配器接口、外部连接器契约），让 `Workflow` 节点显式绑定 `tool_refs` / `mcp_refs` / `skill_refs` / `agent_role` 与人工确认点；
   - 升级 `BuilderDomain` 从“空壳规格”变为**实质产出引擎**：根据 Workflow 节点调用真实 LLM API（复用 `api_models.py` / `builder_llm.py`，无 Key 时支持确定性离线模式）及已注册 Tool/MCP 适配器，产出真实可读、可校验的 Artifact（需求规格、设计文档、代码/参数化脚本、图纸交付包）；
   - 升级 `RunDomain` 与 P3 联动：当 P3 `executor_type="agent"` 任务解锁时自动签发 `ExecutionGrant` 驱动实质执行与测试校验，挂载不可变 `SubmitTaskArtifact` 与 `ExecutionReceipt` 并提交人工验收；验收通过后支持**跨部门下游流转**（例如设计部定稿后自动向采购部发起下游定制 Workflow 并携带已验收 Artifact 摘要），随后把真实证据写入 `ExperiencePort`（同时跑通 `AgentExperienceAdapter` 真实集成测试）。
2. **R2：真实容器安全沙盒（OCI / Docker 适配器 → Rust `sandboxd`）**
   - 实现遵循同一 `SandboxAdapter` 契约的 `DockerSandboxAdapter`（`--network=none`、只读挂载 `inputs:ro`、CPU/内存/PIDs/超时硬限制、临时输出卷、退出 `--rm` 强制清理），在真实容器中运行受限任务并通过 `run_sandbox_adapter_conformance` 与全部安全攻击负例；
   - 随后按 ADR-0001 以 Rust `sandboxd` 封装 OCI / gVisor 策略强制与签名回执。
3. **R3：正式 Web 前端（`web/`：TypeScript + React + Vite）**
   - 冻结单文件 `access.html`，按[UI 设计规则](./UI_DESIGN_GUIDE.zh-CN.md)新建 `web/` 正式前端，一次补齐所有可见操作与证据界面：
     - P3：员工任务执行台（一键启动四域协同 / 人工微调 / 从 0 搭建可拖拽 DAG 草案画布 + Tool/MCP/Skill 节点配置 + AI 建议侧栏）与分层项目看板；
     - P4：四能力域联邦、Tool/MCP 目录与 `AgentExperience` 候选验证/激活/`.exp` 导出挂载台；
     - P5：Execution Grant 签发、声明权限 vs. 实测回执对照与对账审计视图。
4. **R4：受控多语言与专属单组织生产部署（Docker Compose + PostgreSQL + Go 控制面）**
   - 建立 Docker Compose + PostgreSQL 专属部署基座（替换单机 SQLite）；
   - 基于 `protos/duomit/capability/v1/capability.proto` 切出 Go 控制面网关与 Workflow/Run 权威服务，Python 3.14+ 专职承担 Need / Builder / LLM / `AgentExperience` 智能能力单元，通过跨进程 gRPC 跑通 `run_provider_conformance_suite`。

### 工作包

- Execution Grant 契约、有效期、撤销、预算、网络、Artifact、工具、密钥和副作用范围。
- Rust `sandboxd` 执行节点代理，将 Grant 强制映射为 OCI 运行时策略并采集实际权限回执。
- 确定性模拟沙盒与真实容器沙盒两个适配器。
- 对不可信生成代码增加 gVisor 等强化运行时适配器，并与普通 OCI 隔离运行同一契约和攻击负例。
- 临时文件系统、只读输入、输出目录、资源限制和清理。
- 网络默认拒绝、目的地允许列表、代理和数据流出检查。
- 临时密钥注入，不向沙盒传递 Access Session 和长期凭据。
- 外部副作用幂等键、Receipt、未知结果对账和补偿。
- 运行租约、检查点、取消、超时、崩溃和接管。

### 自动化验收

- 沙盒只能读取 Grant 明确列出的 Artifact。
- 未允许的网络、文件、工具、密钥和资源请求被拒绝并审计。
- Membership 撤销使未开始的相关 Grant 失效。
- 外部成功但回执丢失时进入对账状态，不盲目重试。
- 沙盒退出后临时凭据和材料被清理，正式产物和证据仍可追溯。
- 模拟沙盒与容器沙盒通过同一契约测试。

### 可视化验收

- 用户 Command 到 Workflow、政策批准、Execution Grant、沙盒和 Receipt 的全链路。
- Grant 声明权限与沙盒实际观测权限的逐项对照。
- 网络拒绝、预算耗尽、超时、取消、崩溃和接管场景。
- 沙盒创建前、运行中和清理后的资源视图。

### 退出门禁

真实容器沙盒通过全部安全负例；不存在将用户完整 Membership 或会话注入沙盒的路径；外部副作用在崩溃和重复消息下保持可核对。

## P6 经验与能力成长

### 目标

让四个能力域从自己的证据形成独立经验，并在保留来源的前提下形成跨域和企业级经验。

### 工作包

- 原始证据、经验候选、验证中、已发布和已弃用状态机。
- 域内经验的适用条件、策略、结果、成本、风险、证据、置信和版本。
- 跨域协作经验的选择、顺序、并行、交接、冲突和恢复证据。
- 企业级经验对多域、多工作流和资源权衡的引用。
- 每个能力域独立评测集和能力指标向量。
- 经验驱动的能力域新版本、回归、边界、安全、迁移和回滚检查。
- 防止中央经验库覆盖域内经验的所有权和引用规则。

### 自动化验收

- 原始日志不能直接成为正式经验。
- 每条正式经验可追溯到工作流、域版本、Artifact 和评测证据。
- 单域资产导出只包含本域经验，企业 Builder 导出才包含跨域和企业级经验。
- 新经验导致的能力版本必须通过回归和边界测试。
- 失败经验可以发布，但必须声明阻止的错误和适用范围。
- 回滚后旧版本、证据和历史结论仍可审计。

### 可视化验收

- 域内、跨域和企业级经验三层证据血缘图。
- 能力版本升级前后的指标向量和样本范围对照。
- 一条失败经验从证据到验证和发布的完整过程。
- 回归失败、拒绝发布和版本回滚时间线。

### 退出门禁

至少一个能力域根据真实运行证据生成新版本并通过评测；企业级经验引用多个域且不能改写域内结论；全部经验可追溯、可拒绝和可回滚。

## P7 迁移与资产化

### 目标

证明能力可以脱离原组织环境迁移、复现和形成权利清楚的资产，而不是只导出代码或数据库。

### 工作包

- 能力域资产包清单、依赖、内容摘要和组织签名。
- 企业 Builder 完整导出格式和跨域规则。
- 资产护照、所有权、许可、限制、来源和评测声明。
- 凭据、个人数据、客户数据和无转授权内容清理。
- 目标组织导入、依赖解析、权限重新授权和兼容性检查。
- 干净组织中的复现评测和差异报告。
- 来源组织、权利变化、接收组织和派生版本记录。

### 自动化验收

- 资产包不包含原组织凭据、成员身份和未授权数据。
- 修改资产内容后签名验证失败。
- 导入不会自动获得目标组织网络、工具、预算和数据权限。
- 单域资产和完整企业 Builder 的复现范围不同且符合声明。
- 缺少依赖、许可冲突和版本不兼容时导入安全失败。

### 可视化验收

- 导出前后的隐私清理和依赖清单对照。
- 资产护照、签名和权利变化时间线。
- 来源组织与目标组织的权限差异图。
- 干净组织复现指标与原组织声明的差异报告。

### 退出门禁

至少一个能力域资产包和一个完整企业 Builder 能在干净组织中导入，并达到声明的复现水平；任何权限都由目标组织重新授予。

## P8 故障恢复与部署验收

### 目标

把已验证内核组合成首个可部署版本，并证明模块退出、传输替换、备份恢复和受控升级不会破坏组织事实。

### 工作包

- Docker Compose 专属单组织部署配置，组合 Web、Go 网关、能力单元、Rust `sandboxd`、PostgreSQL、S3 兼容对象存储、NATS JetStream 和 OpenTelemetry Collector。
- 用户入口、管理入口、内部数据网络和执行网络隔离。
- 以 NATS JetStream 作为进程内传输之后的第二种生产通信适配器，并完成桥接一致性测试。
- PostgreSQL 权威存储适配器、域级角色隔离、事务性发件箱以及 SQLite → PostgreSQL 迁移验证。
- S3 兼容 Artifact 数据平面、内容摘要复核、断点恢复和元数据/对象一致性对账。
- OpenTelemetry 端到端上下文传播和脱敏；具体指标、日志、追踪后端保持可替换。
- Workflow 协调租约接管、模块隔离、降级和可恢复暂停。
- 数据备份、恢复、Schema 迁移、密钥轮换和版本回滚。
- 审计、指标、追踪、日志脱敏、容量和资源告警。
- 安装、初始化、升级、恢复和卸载操作手册。
- 威胁模型、故障演练和首个发布候选证据包。

### 自动化验收

- 任一普通模块退出不会损坏 Workflow 状态或扩大权限。
- 协调节点退出后兼容节点可以从检查点接管。
- 两种传输实现运行同一契约和恢复测试。
- 备份恢复后组织身份、事件、Artifact、经验和资产签名保持一致。
- 升级失败能够回滚，且不会覆盖历史记录。
- 只有明确网关端口对外暴露，内部数据和沙盒服务默认不可直连。

### 可视化验收

- 模块退出、租约失效、接管和恢复时间线。
- 正常、降级、暂停和隔离状态总览。
- 备份前、恢复后和升级回滚后的状态摘要对照。
- 网络边界、暴露端口和内部通信路径图。
- 发布候选的全部核心不变量覆盖矩阵。

### 退出门禁

完整纵向场景在 Docker 专属部署中重复通过；故障演练、备份恢复、传输替换、视觉回归和安全负例均有同版本证据包；未解决限制已明确阻止相应生产声明。

## 跨阶段工作流

### 每个迭代的固定顺序

1. 从追踪矩阵选择未完成的不变量或里程碑结果。
2. 创建任务说明，固定归属、契约、禁止范围和验收证据。
3. 先写失败的契约、权限和恢复测试。
4. 实现最小纵向变更，不顺手扩展其他阶段功能。
5. 生成事件、Artifact、Receipt 和视觉场景。
6. 运行全量测试、边界检查和受影响视觉回归。
7. 审查事实所有者、权限流和能力域归属。
8. 更新 ADR、追踪矩阵、阶段证据和已知限制。
9. 只有门禁全部通过后关闭任务。

### 每个阶段的固定评审

阶段评审必须回答：

- 能否从用户目标追踪到最终结果和全部证据？
- 每项领域判断属于哪个能力域？
- 是否出现新的中央服务、共享数据库或万能上下文？
- 用户、管理员、能力单元和沙盒权限是否能够相互区分？
- 模块退出后系统进入了什么明确状态？
- 可视化显示的事实是否都有机器断言支持？
- 当前阶段是否通过了核心纲领中的开发准入检查？

评审结论只能是通过、限期补救后重审或退回阶段内，不能使用“基本通过”进入下一阶段。

## 风险与纠偏规则

| 偏离风险 | 早期信号 | 强制纠偏 |
| --- | --- | --- |
| 再次变成 Dify 类应用平台 | 开发重点转向拖拽节点、提示词和应用发布 | 停止 UI 扩展，重新证明能力域经验、评测和资产闭环 |
| 四域退化为固定流水线 | 只有 `Need → Workflow → Builder → Run` 一条函数调用 | 增加重入、并行、省略和暂停测试，拆除中央顺序依赖 |
| 企业 Builder 变成中央大脑 | Builder 直接规划、授权、执行和学习所有内容 | 把判断归还相应能力域，以契约和证据连接 |
| 工作台成为事实中心 | UI 或列表表直接修改 Task 状态 | 禁止合并，改为 Command、Event 和可重建投影 |
| Sandbox 与用户身份混淆 | 每用户常驻容器或沙盒继承登录会话 | 改为 Membership 逻辑隔离和 Run 的短期 Execution Grant |
| 去中心化变成无一致性 | 每个模块自行解释 Workflow 和权限 | 恢复明确聚合、状态版本、租约和权威处理者 |
| 经验变成日志摘要 | 没有适用边界、评测和证据就发布经验 | 退回经验候选，禁止进入能力版本 |
| 视觉测试只看美观 | 只比较截图颜色，不验证事件和权限 | 每张截图绑定场景事件、机器断言和授权摘要 |
| 自动开发扩大范围 | 代理顺手改动权限、Schema 或其他域 | 中止任务，回滚越界改动，缩小任务允许范围 |
| 为分布式而分布式 | 尚无测量问题就引入消息代理和微服务 | 回到模块化单体和第二适配器契约验证 |

出现下列任一情况必须立即停止当前功能开发并进行架构复核：

- Task 可以在没有 Workflow 的情况下存在。
- 模型、Builder、UI 或沙盒能够给自己授权。
- 一个能力域直接读取另一个能力域数据库。
- 工作流只能依赖一个固定协调进程恢复。
- 用户登录态被直接传入执行环境。
- 正式经验没有证据、版本和适用边界。
- 资产导出包含凭据、成员身份或未授权数据。
- 可视化结果无法关联到同版本自动化测试。

## 第一执行批次

技术栈基线批准后的基础批次仍属于 P0/P2 已有增量的工程治理，不扩展新的业务语义：

1. 固定并验证 Python 3.14+ 参考实现的虚拟环境入口，并建立 Go、Rust、Node.js 的版本锁定清单；未支持版本必须明确拒绝执行。
2. 建立覆盖 Python、Go、Rust、TypeScript 和契约生成的跨平台统一测试命令与机器可读报告。
3. 在完整 Python 3.14 环境复现全部遗留测试，分别处理 Tk 可选依赖和本地 HTTP 回环端口限制，不得用跳过核心测试掩盖问题。
4. 建立现有模块迁移清单。
5. 保持 ADR-0001 技术栈决策与本计划一致，并创建 ADR 模板及后续三个 ADR：模块化单体、事实与投影、架构验收台。
6. 创建核心公理追踪矩阵。
7. 建立多语言目标目录空壳、契约源目录和自动依赖边界检查；不在本批次一次性重写现有模块。
8. 定义阶段证据包 Schema 和生成命令。
9. 建立确定性场景夹具规范。
10. 建立只读架构验收台空壳和第一张依赖图。
11. 建立视觉基线审核流程，不接入产品写操作。
12. 生成 P0 候选证据包并按退出门禁评审。

这些工程基线通过评审后，再按阶段采用表迁移具体组件；任何重写都必须保留已有安全负例并提供纵向替换证据。

## 最终交付判定

首个核心版本只有同时满足以下结果才能被称为 duomiT 智能组织运行内核：

- 普通用户能够通过 Membership 和 Access Session 进入组织并参与 Workflow。
- `Need`、`Workflow`、`Builder`、`Run` 分别拥有独立状态、契约、经验和评测。
- Task、权限、Artifact、执行、验收和经验全部处于可追溯 Workflow 生命周期中。
- Run 使用短期 Execution Grant 驱动隔离沙盒，不继承用户完整权限。
- 每个能力域可以替换实现、独立评测和导出资产包。
- 企业 Builder 可以携带多域、跨域契约和企业级经验迁移。
- 模块退出、重复消息、故障、撤权和恢复均有自动化与可视化证据。
- 所有核心不变量在同一发布版本的阶段证据包中通过。

功能数量、页面数量、Agent 数量、节点数量和模型数量都不能替代以上判定。
