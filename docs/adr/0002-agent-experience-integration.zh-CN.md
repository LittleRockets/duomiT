# ADR-0002：能力域经验端口与 AgentExperience 集成边界

- 状态：已接受，按阶段实施
- 日期：2026 年 12 月 1 日
- 决策范围：能力域经验闭环、策略增量验证、受控重放、可迁移 `.exp` 经验包
- 上位约束：[核心框架与开发纲领](../CORE_FRAMEWORK.zh-CN.md)
- 执行计划：[开发策略与阶段执行计划](../DEVELOPMENT_STRATEGY.zh-CN.md)
- 参考项目：`LittleRockets/AgentExperience`（v0.3.0，Apache-2.0）

## 背景

duomiT 的核心公理要求每个能力域（`Need`、`Workflow`、`Builder`、`Run` 及后续扩展域）拥有独立的经验闭环，且正式经验必须经过独立证据验证、具备适用边界、可回滚并支持导出为可迁移企业资产。

`AgentExperience` 已经实现了与上述公理高度一致的通用机制：事件溯源记录、完成与成功分离、基线相对策略增量（Policy Delta）、`CANDIDATE → VALIDATED → ACTIVE` 安全生命周期、Harness/Loop 显式协议（`start` / `start_child` / `select` / `observe` / `feedback` / `complete`）、基于已注册能力标识的受控重放，以及带摘要/Ed25519 签名且默认进入隔离区（quarantine）的 `.exp` 可移植包。

同时，duomiT 的参考内核保持无强制第三方运行时依赖，且不允许任何外部库吞并能力域的独立边界或反向接管 Workflow 权威。

## 决策

1. **端口抽象 + 可选适配器**：
   - duomiT 内核定义零依赖的 `ExperiencePort` 契约（`src/duomit/experience_port.py`），内置确定性参考实现 `ReferenceExperienceStore`，保障离线与 CI 确定性测试零外部依赖。
   - 提供可选适配器 `AgentExperienceAdapter`，在安装 `agent-experience>=0.3,<1` 时将 `ExperiencePort` 桥接到 `AgentExperience` 运行时。
2. **按能力域隔离命名空间**：
   - 每个能力域持有独立的经验实例与存储命名空间（`<organization_id>/domains/<domain>/`），另设独立的跨域/企业级经验命名空间（`<organization_id>/enterprise/`）；禁止把所有能力域混入单一全局经验池。
3. **独立验证结果与人工 Diff 驱动学习**：
   - 仅当任务或工作流经独立验收通过后，才向 `ExperiencePort` 上报成功结果证据；普通运行返回或 `SUBMITTED` 状态不得激活经验。
   - P3 产出的人工草案修改差异（`edit_diff`）、从 0 搭建并通过验收的流程，以及退回返工记录，通过 `observe` 与 `feedback` 反馈给对应能力域。
4. **能力契约与 `.exp` 包对齐**：
   - 四域公开能力统一采用 `<domain>/<action>@<major>` 标识（如 `need/clarify@1`、`workflow/design@1`、`builder/assemble@1`、`run/execute@1`），直接对齐 `AgentExperience` 的能力声明与 `.exp` 挂载绑定。
   - 外部导入的 `.exp` 经验包一律先进入隔离区（`quarantined`），必须经接收组织本地验证后才可激活。

## 风险与防护

- **避免锁定单一库**：业务代码只依赖 `ExperiencePort`，不直接 import `agent_experience` 内部模块；替换其他经验后端不影响 Workflow 语义。
- **避免自动注入失控**：`select_advice` 返回显式建议或 `abstained=True`，由能力域或人工显式采纳并回传 `record_feedback`。
