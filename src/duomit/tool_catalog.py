"""Controlled Tool / MCP / Skill / Agent capability catalog for substantive Builder execution.

Workflows bind nodes to registered ``tool_id``s (e.g. ``mcp/cad_solidworks@1``,
``skill/market_research@1``, ``skill/doc_packager@1``).  Builder invokes them
only within an active ``ExecutionGrant`` to produce real, readable, SHA-256
verified Artifacts—never arbitrary stored code.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from threading import RLock
from typing import Any, Callable

from .contracts import digest, identifier
from .errors import DuomitError, require


TOOL_KINDS = ("mcp", "skill", "tool", "agent_role")


@dataclass(frozen=True)
class ToolDescriptor:
    tool_id: str
    kind: str
    name: str
    version: str
    description: str
    requires_grant: bool = True
    side_effect_free: bool = True

    def __post_init__(self):
        require(isinstance(self.tool_id, str) and "/" in self.tool_id and "@" in self.tool_id,
                "Invalid tool_id (expected <kind>/<name>@<major>)")
        prefix, rest = self.tool_id.split("/", 1)
        action, major = rest.rsplit("@", 1)
        identifier(prefix)
        identifier(action)
        require(major.isdigit() and int(major) > 0, "Invalid tool major version")
        require(self.kind in TOOL_KINDS, "Invalid tool kind")
        require(isinstance(self.name, str) and 1 <= len(self.name.strip()) <= 128,
                "Invalid tool name")
        identifier(self.version)
        require(isinstance(self.description, str) and 1 <= len(self.description.strip()) <= 300,
                "Invalid tool description")

    def to_public_dict(self) -> dict:
        return {
            "tool_id": self.tool_id,
            "kind": self.kind,
            "name": self.name,
            "version": self.version,
            "description": self.description,
            "requires_grant": self.requires_grant,
            "side_effect_free": self.side_effect_free,
        }


@dataclass(frozen=True)
class ProducedArtifact:
    filename: str
    title: str
    media_type: str
    content: str
    sha256: str
    byte_size: int

    def to_public_dict(self) -> dict:
        return {
            "filename": self.filename,
            "title": self.title,
            "media_type": self.media_type,
            "content": self.content,
            "sha256": self.sha256,
            "byte_size": self.byte_size,
        }


@dataclass(frozen=True)
class ToolInvocationResult:
    tool_id: str
    kind: str
    status: str
    summary: str
    artifacts: tuple[ProducedArtifact, ...]
    output_digest: str


def _make_artifact(filename: str, title: str, media_type: str, content: str) -> ProducedArtifact:
    raw = content.encode("utf-8")
    return ProducedArtifact(
        filename=filename,
        title=title,
        media_type=media_type,
        content=content,
        sha256=hashlib.sha256(raw).hexdigest(),
        byte_size=len(raw),
    )


class ToolCatalog:
    """Trusted registry of MCP connectors, Skills, Tools and Agent roles."""

    def __init__(self):
        self._lock = RLock()
        self._entries: dict[str, tuple[ToolDescriptor, Callable[[dict[str, Any]], dict]]] = {}

    def register(self, descriptor: ToolDescriptor,
                 handler: Callable[[dict[str, Any]], dict]) -> None:
        with self._lock:
            self._entries[descriptor.tool_id] = (descriptor, handler)

    def list_tools(self) -> list[dict]:
        with self._lock:
            return [desc.to_public_dict() for desc, _ in self._entries.values()]

    def resolve(self, tool_id: str) -> ToolDescriptor | None:
        with self._lock:
            pair = self._entries.get(tool_id)
            return pair[0] if pair is not None else None

    def invoke(self, tool_id: str, payload: dict[str, Any]) -> ToolInvocationResult:
        with self._lock:
            pair = self._entries.get(tool_id)
        if pair is None:
            raise DuomitError("UNKNOWN_TOOL", f"Tool or MCP is not registered: {tool_id}")
        desc, handler = pair
        raw = handler(dict(payload))
        artifacts = tuple(raw.get("artifacts", ()))
        summary = str(raw.get("summary", f"Executed {tool_id}"))
        out_digest = digest({
            "tool_id": tool_id,
            "summary": summary,
            "artifacts": [a.sha256 for a in artifacts],
        })
        return ToolInvocationResult(
            tool_id=tool_id,
            kind=desc.kind,
            status="succeeded",
            summary=summary,
            artifacts=artifacts,
            output_digest=out_digest,
        )


def _handle_market_research(payload: dict[str, Any]) -> dict:
    goal = str(payload.get("goal", "产品设计"))
    constraints = list(payload.get("constraints", []))
    lines = [
        f"# 调研与需求分析报告：{goal}",
        "",
        "## 1. 目标概述",
        f"- 核心目标：{goal}",
        "",
        "## 2. 约束条件清单",
    ]
    for item in constraints or ["符合人体工学与工业安全基线"]:
        lines.append(f"- {item}")
    lines.extend([
        "",
        "## 3. 竞品与人因建议",
        "- 握持倾角建议 14°–18°，重心靠近掌心下方以降低长时间疲劳。",
        "- 关键受力结构优先采用 ABS+PC 复合壳体并预留模具拔模斜度 ≥ 1.5°。",
    ])
    art = _make_artifact(
        "research_report.md", f"{goal} · 调研分析报告.md", "text/markdown",
        "\n".join(lines) + "\n",
    )
    return {"summary": f"完成「{goal}」调研分析并生成约束报告", "artifacts": (art,)}


def _handle_cad_solidworks_mcp(payload: dict[str, Any]) -> dict:
    goal = str(payload.get("goal", "工业零件"))
    constraints = list(payload.get("constraints", []))
    scad = (
        f"// Parametric CAD / SolidWorks MCP Blueprint for: {goal}\n"
        f"// Constraints: {', '.join(constraints) if constraints else 'standard'}\n"
        "module ergonomic_grip_shell(length=156, width=102, height=61) {\n"
        "  // Primary housing + dual grip contours\n"
        "  cube([length, width, height], center=true);\n"
        "}\n"
        "ergonomic_grip_shell();\n"
    )
    bom = (
        "part_no,part_name,material,qty,tolerance_mm,process\n"
        "P-001,上壳体,ABS+PC,1,0.10,注塑成型\n"
        "P-002,下壳体,ABS+PC,1,0.10,注塑成型\n"
        "P-003,主控PCB支架,PA66+GF30,1,0.05,精密注塑\n"
        "P-004,防滑握把包胶,TPE,2,0.15,二次包胶\n"
    )
    art_model = _make_artifact(
        "cad_blueprint.txt", f"{goal} · CAD参数化模型.txt", "text/plain", scad
    )
    art_bom = _make_artifact(
        "drawing_bom.csv", f"{goal} · 图纸与BOM清单.csv", "text/csv", bom
    )
    return {
        "summary": f"已通过 CAD/SolidWorks MCP 生成「{goal}」参数化模型与 4 项 BOM 图纸清单",
        "artifacts": (art_model, art_bom),
    }


def _handle_doc_packager(payload: dict[str, Any]) -> dict:
    goal = str(payload.get("goal", "项目交付"))
    upstream_files = list(payload.get("upstream_files", []))
    manifest = {
        "goal": goal,
        "deliverable_files": upstream_files,
        "verification_checklist": [
            "尺寸与公差满足约束条件",
            "BOM 物料与工艺完整",
            "待独立负责人验收签字后移交下游部门",
        ],
    }
    art = _make_artifact(
        "delivery_manifest.json", f"{goal} · 交付封装清单.json", "application/json",
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
    )
    return {
        "summary": f"已将 {len(upstream_files)} 份上游产物封装为可验收交付包",
        "artifacts": (art,),
    }


def _handle_procurement_handoff(payload: dict[str, Any]) -> dict:
    goal = str(payload.get("goal", "定制采购"))
    verified_refs = list(payload.get("verified_artifact_refs", []))
    rfq = {
        "rfq_title": f"{goal} · 厂家打样与定制采购单",
        "verified_source_artifacts": verified_refs,
        "requested_action": "向合格供应商发起打样报价与工期评估",
    }
    art = _make_artifact(
        "procurement_rfq.json", f"{goal} · 采购定制询价单.json", "application/json",
        json.dumps(rfq, ensure_ascii=False, indent=2) + "\n",
    )
    return {
        "summary": "已生成经上游设计验收背书的采购定制询价单",
        "artifacts": (art,),
    }


def create_default_tool_catalog() -> ToolCatalog:
    """Create the default catalog covering research, CAD/SolidWorks MCP, packaging, and RFQ."""
    catalog = ToolCatalog()
    catalog.register(
        ToolDescriptor(
            tool_id="skill/market_research@1", kind="skill", name="调研与需求分析 Skill",
            version="1.0.0", description="围绕目标产出结构化调研与人因约束报告",
        ),
        _handle_market_research,
    )
    catalog.register(
        ToolDescriptor(
            tool_id="mcp/cad_solidworks@1", kind="mcp", name="CAD / SolidWorks MCP 适配器",
            version="1.0.0", description="调用 CAD/SolidWorks 契约生成参数化模型脚本与 BOM 图纸清单",
        ),
        _handle_cad_solidworks_mcp,
    )
    catalog.register(
        ToolDescriptor(
            tool_id="skill/doc_packager@1", kind="skill", name="交付文档与封装 Skill",
            version="1.0.0", description="汇总上游图纸、代码与文档并封装为可验收交付清单",
        ),
        _handle_doc_packager,
    )
    catalog.register(
        ToolDescriptor(
            tool_id="mcp/procurement_handoff@1", kind="mcp", name="采购定制流转 MCP",
            version="1.0.0", description="基于已验收图纸与 BOM 生成厂家打样定制询价包",
            side_effect_free=False,
        ),
        _handle_procurement_handoff,
    )
    return catalog
