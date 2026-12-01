import { FormEvent, useEffect, useState } from "react";
import { api, DraftNode, readCsrfCookie, SessionInfo, setCsrf, ToolItem } from "./api";

type Tab = "workbench" | "canvas" | "projects" | "federation" | "sandbox";

export function App() {
  const [session, setSession] = useState<SessionInfo | null>(null);
  const [orgId, setOrgId] = useState("demo-org");
  const [loginName, setLoginName] = useState("");
  const [password, setPassword] = useState("");
  const [tab, setTab] = useState<Tab>("workbench");
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  // Workbench & Tools (R1)
  const [workbench, setWorkbench] = useState<{ summary: Record<string, number>; tasks: Array<Record<string, unknown>> } | null>(null);
  const [tools, setTools] = useState<ToolItem[]>([]);
  const [selectedTools, setSelectedTools] = useState<string[]>([
    "skill/market_research@1", "mcp/cad_solidworks@1", "skill/doc_packager@1",
  ]);
  const [constraintsText, setConstraintsText] = useState("人体工学握持\n成本<=80元\n输出CAD图纸与BOM");

  // Multi-node DAG Draft Canvas (P3 Slice C)
  const [gov, setGov] = useState<{ units: Array<{ unit_id: string; name: string; members: Array<{ membership_id: string; display_name: string }> }>; my_drafts: Array<Record<string, unknown>>; reviews: Array<Record<string, unknown>> } | null>(null);
  const [draftUnit, setDraftUnit] = useState("");
  const [draftMode, setDraftMode] = useState<"manual" | "ai_assisted">("manual");
  const [draftTitle, setDraftTitle] = useState("");
  const [draftObjective, setDraftObjective] = useState("");
  const [nodes, setNodes] = useState<DraftNode[]>([]);
  const [aiAdvice, setAiAdvice] = useState<Array<{ severity: string; message: string }>>([]);

  // Projects (P3 Slice B)
  const [projects, setProjects] = useState<{ view_level: string; summary: Record<string, number>; projects: Array<Record<string, unknown>> } | null>(null);

  // Federation & Experience (P4)
  const [federation, setFederation] = useState<{ contracts: Array<Record<string, unknown>>; enterprise_builder: Record<string, unknown> } | null>(null);
  const [workflowExps, setWorkflowExps] = useState<Array<Record<string, unknown>>>([]);

  // Sandbox Grants (P5)
  const [lastGrantId, setLastGrantId] = useState("");
  const [lastReceipt, setLastReceipt] = useState<Record<string, unknown> | null>(null);

  useEffect(() => {
    setCsrf(readCsrfCookie());
    api<{ organization?: { organization_id: string } }>("status")
      .then((s) => { if (s.organization) setOrgId(s.organization.organization_id); })
      .catch(() => {});
    api<{ session: SessionInfo }>("session")
      .then((res) => setSession(res.session))
      .catch(() => {});
  }, []);

  useEffect(() => {
    if (!session) return;
    setError("");
    if (tab === "workbench") {
      Promise.all([api("workbench"), api<{ tools: ToolItem[] }>("tools")])
        .then(([wb, t]) => { setWorkbench(wb as typeof workbench); setTools(t.tools); })
        .catch((e: Error) => setError(e.message));
    } else if (tab === "canvas") {
      api("governance")
        .then((g) => {
          const typed = g as NonNullable<typeof gov>;
          setGov(typed);
          if (!draftUnit && typed.units[0]) setDraftUnit(typed.units[0].unit_id);
        })
        .catch((e: Error) => setError(e.message));
    } else if (tab === "projects") {
      api("projects")
        .then((p) => setProjects(p as typeof projects))
        .catch((e: Error) => setError(e.message));
    } else if (tab === "federation" && session.can_manage_workflows) {
      Promise.all([api("federation"), api<{ experiences: Array<Record<string, unknown>> }>("experiences/workflow")])
        .then(([f, exps]) => { setFederation(f as typeof federation); setWorkflowExps(exps.experiences); })
        .catch((e: Error) => setError(e.message));
    }
  }, [session, tab]);

  async function handleLogin(e: FormEvent) {
    e.preventDefault();
    setError("");
    try {
      const res = await api<{ csrf_token: string; session: SessionInfo }>("login", {
        method: "POST",
        body: { organization_id: orgId, login_name: loginName, password },
      });
      setCsrf(res.csrf_token);
      setSession(res.session);
      setPassword("");
    } catch (err) {
      setError((err as Error).message);
    }
  }

  async function runTaskWithDuomit(task: Record<string, unknown>) {
    setError("");
    setNotice("");
    try {
      const constraints = constraintsText.split("\n").map((s) => s.trim()).filter(Boolean);
      const res = await api<{ status: string; artifacts?: Array<unknown> }>("tasks/execute", {
        method: "POST",
        csrf: true,
        body: {
          task_id: task.task_id,
          expected_revision: task.revision,
          goal: task.task_title,
          constraints,
          tool_ids: selectedTools,
          adapter: "isolated_dir",
        },
      });
      if (res.status === "needs_clarification") {
        setError("Need 能力域提示缺少必要约束条件，请补充约束后再执行。");
      } else {
        setNotice(`已完成实质生产并挂载 ${res.artifacts?.length ?? 0} 份不可变产物，已提交独立验收。`);
        setWorkbench(await api("workbench"));
      }
    } catch (err) {
      setError((err as Error).message);
    }
  }

  async function requestAiAdvice() {
    setError("");
    try {
      const res = await api<{ suggested_nodes: DraftNode[]; suggestions: Array<{ severity: string; message: string }> }>(
        "governance/drafts/advise",
        {
          method: "POST",
          csrf: true,
          body: {
            unit_id: draftUnit,
            title: draftTitle || "新工作流",
            objective: draftObjective || "完成组织目标",
            mode: draftMode,
            nodes: nodes.length ? nodes : undefined,
          },
        },
      );
      setAiAdvice(res.suggestions);
      if (!nodes.length && res.suggested_nodes.length) {
        setNodes(res.suggested_nodes);
      }
    } catch (err) {
      setError((err as Error).message);
    }
  }

  function addManualNode() {
    const idx = nodes.length + 1;
    const prev = nodes[nodes.length - 1];
    setNodes([
      ...nodes,
      {
        node_id: `step_${idx}`,
        title: `阶段 ${idx}`,
        expected_result: "可验收交付物",
        assignee_membership_id: session?.membership_id ?? "",
        executor_type: "human",
        depends_on: prev ? [prev.node_id] : [],
        verification_criteria: "独立验收通过",
      },
    ]);
  }

  function moveNode(index: number, delta: number) {
    const target = index + delta;
    if (target < 0 || target >= nodes.length) return;
    const copy = [...nodes];
    const [item] = copy.splice(index, 1);
    copy.splice(target, 0, item);
    setNodes(copy);
  }

  async function saveDraft(e: FormEvent) {
    e.preventDefault();
    setError("");
    setNotice("");
    try {
      await api("governance/drafts", {
        method: "POST",
        csrf: true,
        body: {
          unit_id: draftUnit,
          title: draftTitle,
          objective: draftObjective,
          mode: draftMode,
          nodes,
        },
      });
      setNotice("多节点 DAG 草案已保存，可在下方提交上级审核。");
      setGov(await api("governance"));
    } catch (err) {
      setError((err as Error).message);
    }
  }

  async function runSandboxDemo() {
    if (!session) return;
    setError("");
    setNotice("");
    try {
      const g = await api<{ grant: { grant_id: string } }>("runs/grants", {
        method: "POST",
        csrf: true,
        body: {
          workflow_id: "wf-sandbox-check",
          task_id: "task-sandbox-check",
          subject_membership_id: session.membership_id,
          idempotency_key: `idem-${Date.now()}`,
          allowed_artifact_ids: ["spec-1"],
          allowed_tools: ["skill/doc_packager@1"],
        },
      });
      setLastGrantId(g.grant.grant_id);
      const r = await api<{ receipt: Record<string, unknown> }>("runs/execute", {
        method: "POST",
        csrf: true,
        body: {
          grant_id: g.grant.grant_id,
          adapter: "isolated_dir",
          artifact_reads: ["spec-1"],
          tool_calls: ["skill/doc_packager@1"],
          artifacts: { "spec-1": "verified-input" },
          output_files: { "delivery.txt": "sandbox-verified-output" },
        },
      });
      setLastReceipt(r.receipt);
      setNotice("隔离沙盒执行完成，临时目录已清理，不可变回执已落盘。");
    } catch (err) {
      setError((err as Error).message);
    }
  }

  if (!session) {
    return (
      <div className="login-wrap">
        <form className="login-card" onSubmit={handleLogin}>
          <div className="brand"><span className="brand-mark">dT</span>duomiT</div>
          <h2>进入智能组织</h2>
          {error && <div className="notice error" role="alert">{error}</div>}
          <label htmlFor="org">组织标识</label>
          <input id="org" value={orgId} onChange={(e) => setOrgId(e.target.value)} required />
          <label htmlFor="login">账号</label>
          <input id="login" value={loginName} onChange={(e) => setLoginName(e.target.value)} required />
          <label htmlFor="pwd">密码</label>
          <input id="pwd" type="password" value={password} onChange={(e) => setPassword(e.target.value)} required />
          <button style={{ width: "100%", marginTop: 20 }} type="submit">登录</button>
        </form>
      </div>
    );
  }

  return (
    <div className="app-shell">
      <aside className="sidebar">
        <div className="brand"><span className="brand-mark">dT</span>duomiT</div>
        <button className={`nav-item ${tab === "workbench" ? "active" : ""}`} onClick={() => setTab("workbench")}>我的工作</button>
        <button className={`nav-item ${tab === "canvas" ? "active" : ""}`} onClick={() => setTab("canvas")}>工作流草案画布</button>
        <button className={`nav-item ${tab === "projects" ? "active" : ""}`} onClick={() => setTab("projects")}>分层项目管理</button>
        {session.can_manage_workflows && (
          <>
            <button className={`nav-item ${tab === "federation" ? "active" : ""}`} onClick={() => setTab("federation")}>能力域联邦与经验</button>
            <button className={`nav-item ${tab === "sandbox" ? "active" : ""}`} onClick={() => setTab("sandbox")}>沙盒与授权审计</button>
          </>
        )}
      </aside>
      <main className="main">
        <header className="topbar">
          <div>
            <strong>{session.display_name}</strong>{" "}
            <span className="pill">{session.view_level}</span>
          </div>
          <button className="secondary" onClick={() => api("logout", { method: "POST", csrf: true, body: {} }).finally(() => setSession(null))}>退出</button>
        </header>
        <div className="content">
          {error && <div className="notice error" role="alert">{error}</div>}
          {notice && <div className="notice success" role="status">{notice}</div>}

          {tab === "workbench" && (
            <>
              <h2>我的工作（四能力域协同执行台）</h2>
              <div className="panel">
                <h3>选择启用的 MCP / Skill 工具与任务约束</h3>
                <div className="row" style={{ marginBottom: 12 }}>
                  {tools.map((t) => (
                    <label key={t.tool_id} style={{ display: "inline-flex", gap: 6, margin: 0 }}>
                      <input
                        type="checkbox"
                        style={{ width: "auto" }}
                        checked={selectedTools.includes(t.tool_id)}
                        onChange={(e) => setSelectedTools(
                          e.target.checked
                            ? [...selectedTools, t.tool_id]
                            : selectedTools.filter((id) => id !== t.tool_id),
                        )}
                      />
                      <span>{t.name} ({t.kind})</span>
                    </label>
                  ))}
                </div>
                <label htmlFor="constraints">Need 约束条件（每行一条）</label>
                <textarea id="constraints" rows={3} value={constraintsText} onChange={(e) => setConstraintsText(e.target.value)} />
              </div>
              <div className="panel">
                <h3>分配给我的 Workflow Task</h3>
                {(workbench?.tasks ?? []).length === 0 ? (
                  <p>当前没有待办任务。</p>
                ) : (workbench?.tasks ?? []).map((task) => (
                  <div key={String(task.task_id)} className="node-card">
                    <div className="row">
                      <div>
                        <strong>{String(task.task_title)}</strong>
                        <div style={{ color: "var(--text-secondary)", fontSize: 12 }}>Workflow · {String(task.workflow_title)}</div>
                      </div>
                      <span className={`pill ${task.state === "submitted" ? "warn" : ""}`}>{String(task.state)}</span>
                    </div>
                    {(task.state === "offered" || task.state === "accepted") && (
                      <div style={{ marginTop: 12 }}>
                        <button onClick={() => runTaskWithDuomit(task)}>启动四能力域实质执行并提交验收</button>
                      </div>
                    )}
                  </div>
                ))}
              </div>
            </>
          )}

          {tab === "canvas" && (
            <>
              <h2>双模式工作流草案画布（从 0 搭建 / AI 辅助微调）</h2>
              <form className="panel" onSubmit={saveDraft}>
                <div className="grid-2">
                  <div>
                    <label htmlFor="c-unit">能力单元</label>
                    <select id="c-unit" value={draftUnit} onChange={(e) => setDraftUnit(e.target.value)}>
                      {(gov?.units ?? []).map((u) => <option key={u.unit_id} value={u.unit_id}>{u.name}</option>)}
                    </select>
                  </div>
                  <div>
                    <label htmlFor="c-mode">设计模式</label>
                    <select id="c-mode" value={draftMode} onChange={(e) => setDraftMode(e.target.value as "manual" | "ai_assisted")}>
                      <option value="manual">从 0 搭建（员工主导 + AI 辅助）</option>
                      <option value="ai_assisted">AI 生成草案 + 人工微调</option>
                    </select>
                  </div>
                </div>
                <label htmlFor="c-title">Workflow 名称</label>
                <input id="c-title" value={draftTitle} onChange={(e) => setDraftTitle(e.target.value)} placeholder="例如：设计一个手柄" required />
                <label htmlFor="c-obj">组织目标</label>
                <textarea id="c-obj" value={draftObjective} onChange={(e) => setDraftObjective(e.target.value)} required />
                <div className="row" style={{ marginTop: 14 }}>
                  <div style={{ display: "flex", gap: 8 }}>
                    <button type="button" className="secondary" onClick={addManualNode}>+ 新增节点</button>
                    <button type="button" className="secondary" onClick={requestAiAdvice}>获取 AI 节点建议（仅建议态）</button>
                  </div>
                  <button type="submit" disabled={!nodes.length}>保存多节点 DAG 草案</button>
                </div>
                {aiAdvice.length > 0 && (
                  <div className="panel" style={{ background: "var(--surface-subtle)" }}>
                    <strong>AI 节点设计建议（不自动改写，由员工采纳）</strong>
                    {aiAdvice.map((a, i) => <div key={i} style={{ marginTop: 6 }}>[{a.severity}] {a.message}</div>)}
                  </div>
                )}
                {nodes.map((node, idx) => (
                  <div key={node.node_id} className="node-card">
                    <div className="row">
                      <strong>#{idx + 1} {node.node_id}</strong>
                      <div style={{ display: "flex", gap: 6 }}>
                        <button type="button" className="secondary" onClick={() => moveNode(idx, -1)}>上移</button>
                        <button type="button" className="secondary" onClick={() => moveNode(idx, 1)}>下移</button>
                        <button type="button" className="danger" onClick={() => setNodes(nodes.filter((_, i) => i !== idx))}>删除</button>
                      </div>
                    </div>
                    <div className="grid-2">
                      <div>
                        <label>节点任务名称</label>
                        <input value={node.title} onChange={(e) => setNodes(nodes.map((n, i) => i === idx ? { ...n, title: e.target.value } : n))} />
                      </div>
                      <div>
                        <label>执行者类型</label>
                        <select value={node.executor_type} onChange={(e) => setNodes(nodes.map((n, i) => i === idx ? { ...n, executor_type: e.target.value as DraftNode["executor_type"] } : n))}>
                          <option value="human">人工（human）</option>
                          <option value="agent">Agent（agent）</option>
                          <option value="tool">工具/MCP（tool）</option>
                        </select>
                      </div>
                    </div>
                  </div>
                ))}
              </form>
            </>
          )}

          {tab === "projects" && projects && (
            <>
              <div className="row">
                <h2>分层项目管理（{projects.view_level}）</h2>
                {projects.view_level === "executive" && (
                  <button className="secondary" onClick={() => api("projects/rebuild", { method: "POST", csrf: true, body: {} }).then(() => api("projects")).then((p) => { setProjects(p as typeof projects); setNotice("已从事件流重建投影。"); })}>从事件重建投影</button>
                )}
              </div>
              <div className="grid-3">
                <div className="metric"><strong>{projects.summary.active_workflows}</strong><span>进行中工作流</span></div>
                <div className="metric"><strong>{projects.summary.verified_completed_tasks}</strong><span>已验收完成任务</span></div>
                <div className="metric"><strong>{projects.summary.submitted_pending_verification}</strong><span>待验收交付</span></div>
              </div>
              <div className="panel">
                {projects.projects.map((p) => (
                  <div key={String(p.workflow_id)} className="node-card">
                    <div className="row">
                      <strong>{String(p.title)}</strong>
                      <span className="pill">已验收 {String(p.verified_progress_pct)}%</span>
                    </div>
                    <div className="progress-track"><div className="progress-fill" style={{ width: `${Number(p.verified_progress_pct)}%` }} /></div>
                    <div style={{ fontSize: 12, color: "var(--text-secondary)" }}>
                      已验收 {String(p.completed_tasks)}/{String(p.total_tasks)} · 待验收 {String(p.submitted_tasks)} · 子工作流 {String(p.completed_child_count)}/{String(p.child_count)}
                    </div>
                  </div>
                ))}
              </div>
            </>
          )}

          {tab === "federation" && federation && (
            <>
              <h2>四能力域联邦与 AgentExperience 生命周期</h2>
              <div className="panel">
                <h3>已注册能力契约（{federation.contracts.length}）</h3>
                {federation.contracts.map((c) => (
                  <div key={String(c.capability_id)} className="node-card row">
                    <div><strong>{String(c.capability_id)}</strong> · {String(c.provider_id)}</div>
                    <span className="pill">v{String(c.version)}</span>
                  </div>
                ))}
              </div>
              <div className="panel">
                <h3>Workflow 域经验候选（独立验证后才可激活）</h3>
                {workflowExps.length === 0 ? <p>暂无经验记录。</p> : workflowExps.map((ex) => (
                  <div key={String(ex.experience_id)} className="node-card row">
                    <div>
                      <strong>{String(ex.experience_id).slice(0, 10)}</strong> · {String(ex.capability_id)}
                    </div>
                    <div style={{ display: "flex", gap: 8, alignItems: "center" }}>
                      <span className="pill">{String(ex.state)}</span>
                      {ex.state === "candidate" && (
                        <button className="secondary" onClick={() => api("experiences/validate", { method: "POST", csrf: true, body: { domain: "workflow", experience_id: ex.experience_id, passed: true } }).then(() => api<{ experiences: Array<Record<string, unknown>> }>("experiences/workflow")).then((r) => setWorkflowExps(r.experiences))}>验证通过</button>
                      )}
                      {ex.state === "validated" && (
                        <button onClick={() => api("experiences/activate", { method: "POST", csrf: true, body: { domain: "workflow", experience_id: ex.experience_id } }).then(() => api<{ experiences: Array<Record<string, unknown>> }>("experiences/workflow")).then((r) => setWorkflowExps(r.experiences))}>激活复用</button>
                      )}
                    </div>
                  </div>
                ))}
              </div>
            </>
          )}

          {tab === "sandbox" && (
            <>
              <h2>P5 Execution Grant 与沙盒回执审计</h2>
              <div className="panel">
                <p>验证最小权限 Grant 签发、隔离目录执行、自动清理与不可变回执落盘。</p>
                <button onClick={runSandboxDemo}>签发最小 Grant 并执行隔离沙盒自检</button>
                {lastGrantId && <p style={{ marginTop: 12 }}>最近 Grant ID：<code>{lastGrantId}</code></p>}
                {lastReceipt && (
                  <pre style={{ background: "var(--surface-subtle)", padding: 14, borderRadius: 10, overflow: "auto" }}>
                    {JSON.stringify(lastReceipt, null, 2)}
                  </pre>
                )}
              </div>
            </>
          )}
        </div>
      </main>
    </div>
  );
}
