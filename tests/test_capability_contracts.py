from pathlib import Path
import unittest

from duomit.capability_contracts import (
    BuilderDomainModularV1,
    NeedDomainStrictV1,
    RunDomainAuditedV1,
    WorkflowDomainParallelV1,
    run_provider_conformance_suite,
)
from duomit.capability_domains import (
    BuilderDomain,
    CapabilityFederation,
    CrossDomainCoordinator,
    NeedDomain,
    RunDomain,
    WorkflowDomain,
)
from duomit.experience_port import ReferenceExperienceStore


class CapabilityContractsAndExitGateTests(unittest.TestCase):
    def test_all_eight_providers_pass_public_conformance_suite(self):
        provider_classes = (
            NeedDomain,
            WorkflowDomain,
            BuilderDomain,
            RunDomain,
            NeedDomainStrictV1,
            WorkflowDomainParallelV1,
            BuilderDomainModularV1,
            RunDomainAuditedV1,
        )
        for cls in provider_classes:
            store = ReferenceExperienceStore()
            self.addCleanup(store.close)
            provider = cls(experience_port=store)
            report = run_provider_conformance_suite(provider)
            self.assertTrue(report["conformance_passed"])

    def test_same_enterprise_goal_completes_across_two_distinct_module_combinations(self):
        goal_stages = [
            [{"step_id": "n1", "capability_id": "need/clarify@1",
              "payload": {"goal": "跨模块组合交付", "constraints": ["零停机", "独立验收"]}}],
            [{"step_id": "w1", "capability_id": "workflow/design@1",
              "payload": {"goal": "跨模块组合交付"}}],
            [{"step_id": "b1", "capability_id": "builder/assemble@1",
              "payload": {"goal": "跨模块组合交付", "deliverables": ["交付清单"]}}],
            [{"step_id": "r1", "capability_id": "run/execute@1",
              "payload": {"goal": "跨模块组合交付"}}],
        ]

        # Combination A: baseline reference providers
        exp_a = ReferenceExperienceStore()
        self.addCleanup(exp_a.close)
        fed_a = CapabilityFederation()
        for p in (NeedDomain(experience_port=exp_a),
                  WorkflowDomain(experience_port=exp_a),
                  BuilderDomain(experience_port=exp_a),
                  RunDomain(experience_port=exp_a)):
            fed_a.register(p)
        exec_a = CrossDomainCoordinator(fed_a, enterprise_experience=exp_a).start(
            organization_id="org-exit", workflow_id="wf-combo-a", stages=goal_stages
        )

        # Combination B: completely distinct alternate providers
        exp_b = ReferenceExperienceStore()
        self.addCleanup(exp_b.close)
        fed_b = CapabilityFederation()
        for p in (NeedDomainStrictV1(experience_port=exp_b),
                  WorkflowDomainParallelV1(experience_port=exp_b),
                  BuilderDomainModularV1(experience_port=exp_b),
                  RunDomainAuditedV1(experience_port=exp_b)):
            fed_b.register(p)
        exec_b = CrossDomainCoordinator(fed_b, enterprise_experience=exp_b).start(
            organization_id="org-exit", workflow_id="wf-combo-b", stages=goal_stages
        )

        self.assertEqual((exec_a.state, exec_b.state), ("completed", "completed"))
        self.assertEqual(
            [s["domain"] for s in exec_a.completed_steps],
            [s["domain"] for s in exec_b.completed_steps],
        )
        self.assertNotEqual(
            {s["provider_id"] for s in exec_a.completed_steps},
            {s["provider_id"] for s in exec_b.completed_steps},
        )

        proto = (Path(__file__).resolve().parents[1]
                 / "protos" / "duomit" / "capability" / "v1" / "capability.proto")
        self.assertTrue(proto.is_file())
        self.assertIn("service CapabilityUnitService", proto.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
