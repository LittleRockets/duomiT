import unittest

from duomit.capability_domains import (
    BuilderDomain,
    CapabilityFederation,
    CrossDomainCoordinator,
    EnterpriseBuilderView,
    NeedDomain,
    RunDomain,
    WorkflowDomain,
)
from duomit.experience_port import ReferenceExperienceStore


class CapabilityDomainsP4Tests(unittest.TestCase):
    def setUp(self):
        self.experience = ReferenceExperienceStore()
        self.addCleanup(self.experience.close)
        self.need = NeedDomain(experience_port=self.experience)
        self.workflow = WorkflowDomain(experience_port=self.experience)
        self.builder = BuilderDomain(experience_port=self.experience)
        self.run = RunDomain(experience_port=self.experience)
        self.federation = CapabilityFederation()
        for domain in (self.need, self.workflow, self.builder, self.run):
            self.federation.register(domain)
        self.coordinator = CrossDomainCoordinator(
            self.federation, enterprise_experience=self.experience
        )

    def test_four_domains_run_independent_evaluation_fixtures_with_isolated_evidence(self):
        evals = [
            self.need.evaluate("org-1", [
                {"payload": {"goal": "交付", "constraints": ["两周内"]}, "expected_status": "succeeded"},
                {"payload": {"goal": "缺少约束"}, "expected_status": "needs_clarification"},
            ]),
            self.workflow.evaluate("org-1", [
                {"payload": {"goal": "交付"}, "expected_status": "succeeded"},
            ]),
            self.builder.evaluate("org-1", [
                {"payload": {"goal": "交付", "deliverables": ["清单"]}, "expected_status": "succeeded"},
            ]),
            self.run.evaluate("org-1", [
                {"payload": {"goal": "交付"}, "expected_status": "succeeded"},
            ]),
        ]
        self.assertTrue(all(item["pass_rate"] == 1.0 for item in evals))
        # Each domain records only its own evidence and its own experience namespace.
        self.assertEqual({e["domain"] for e in self.need.public_evidence()}, {"need"})
        self.assertEqual({e["domain"] for e in self.builder.public_evidence()}, {"builder"})
        self.assertEqual(
            {e["domain"] for e in self.experience.list_experiences("org-1", "need")}, {"need"}
        )
        self.assertEqual(
            {e["domain"] for e in self.experience.list_experiences("org-1", "builder")}, {"builder"}
        )

    def test_full_four_domain_goal_and_enterprise_builder_distinction(self):
        execution = self.coordinator.start(
            organization_id="org-1", workflow_id="wf-goal-1",
            stages=[
                [{"step_id": "s_need", "capability_id": "need/clarify@1",
                  "payload": {"goal": "客户上线交付", "constraints": ["零停机"]}}],
                [{"step_id": "s_wf", "capability_id": "workflow/design@1",
                  "payload": {"goal": "客户上线交付"}}],
                [{"step_id": "s_bld", "capability_id": "builder/assemble@1",
                  "payload": {"goal": "客户上线交付", "deliverables": ["上线清单"]}}],
                [{"step_id": "s_run", "capability_id": "run/execute@1",
                  "payload": {"goal": "客户上线交付"}}],
            ],
        )
        self.assertEqual(execution.state, "completed")
        self.assertEqual([s["domain"] for s in execution.completed_steps],
                         ["need", "workflow", "builder", "run"])
        self.assertTrue(execution.outputs_by_step["s_run"]["simulated"])
        self.assertEqual(execution.outputs_by_step["s_run"]["side_effects"], [])

        enterprise_view_before = EnterpriseBuilderView(self.federation, self.experience).snapshot("org-1")
        self.assertEqual(enterprise_view_before["object_kind"], "enterprise_builder")
        self.assertEqual(self.builder.object_kind, "capability_domain")
        # Completion alone never self-creates enterprise experience before independent review.
        self.assertEqual(enterprise_view_before["enterprise_experiences"], [])
        self.coordinator.verify_execution(
            execution.execution_id, verifier_id="owner-1", passed=True,
            note="Independently verified four-domain delivery",
        )
        enterprise_view = EnterpriseBuilderView(self.federation, self.experience).snapshot("org-1")
        self.assertEqual(len(enterprise_view["enterprise_experiences"]), 1)
        self.assertIn("builder/assemble@1", enterprise_view["capability_domains"])

    def test_reentry_into_need_domain_succeeds_after_clarification(self):
        def supply_constraints(missing_output, attempt):
            self.assertEqual(attempt, 1)
            self.assertEqual(missing_output["missing"], ["constraints"])
            return {"constraints": ["预算不超过 5 万"]}

        execution = self.coordinator.start(
            organization_id="org-1", workflow_id="wf-reentry",
            stages=[
                [{"step_id": "s_need", "capability_id": "need/clarify@1",
                  "payload": {"goal": "采购评估"}}],
                [{"step_id": "s_run", "capability_id": "run/execute@1",
                  "payload": {"goal": "采购评估"}}],
            ],
            clarification_resolver=supply_constraints,
        )
        self.assertEqual(execution.state, "completed")
        need_attempts = [s for s in execution.completed_steps if s["step_id"] == "s_need"]
        self.assertEqual(len(need_attempts), 2)
        self.assertEqual([a["status"] for a in need_attempts],
                         ["needs_clarification", "succeeded"])

    def test_parallel_stage_and_legal_domain_omission(self):
        # Stage 1 runs workflow + builder in parallel; Need is legally omitted!
        execution = self.coordinator.start(
            organization_id="org-1", workflow_id="wf-parallel-omit",
            stages=[
                [
                    {"step_id": "p_wf", "capability_id": "workflow/design@1",
                     "payload": {"goal": "并行校验"}},
                    {"step_id": "p_bld", "capability_id": "builder/assemble@1",
                     "payload": {"goal": "并行校验"}},
                ],
                [{"step_id": "p_run", "capability_id": "run/execute@1",
                  "payload": {"goal": "并行校验"}}],
            ],
        )
        self.assertEqual(execution.state, "completed")
        domains_used = {s["domain"] for s in execution.completed_steps}
        self.assertEqual(domains_used, {"workflow", "builder", "run"})
        self.assertNotIn("need", domains_used)

    def test_missing_capability_pauses_safely_and_resumes_after_registration(self):
        self.federation.unregister("builder/assemble@1")
        paused = self.coordinator.start(
            organization_id="org-1", workflow_id="wf-pause-resume",
            stages=[
                [{"step_id": "s_need", "capability_id": "need/clarify@1",
                  "payload": {"goal": "缺能力测试", "constraints": ["合规"]}}],
                [{"step_id": "s_bld", "capability_id": "builder/assemble@1",
                  "payload": {"goal": "缺能力测试"}}],
                [{"step_id": "s_run", "capability_id": "run/execute@1",
                  "payload": {"goal": "缺能力测试"}}],
            ],
        )
        self.assertEqual(paused.state, "paused")
        self.assertEqual(paused.pause_reason, "MISSING_CAPABILITY")
        self.assertEqual(paused.missing_capability_id, "builder/assemble@1")
        self.assertEqual(paused.next_stage_index, 1)

        # Register compatible replacement Builder provider and resume from checkpoint.
        alt_builder = BuilderDomain(
            provider_id="builder-alt-v2", version="2.0.0", experience_port=self.experience
        )
        self.federation.register(alt_builder)
        resumed = self.coordinator.resume(paused.execution_id)
        self.assertEqual(resumed.state, "completed")
        self.assertEqual(resumed.outputs_by_step["s_bld"]["assembled_by"], "builder-alt-v2")

    def test_replacing_capability_unit_preserves_workflow_core_semantics(self):
        stages = [
            [{"step_id": "s_need", "capability_id": "need/clarify@1",
              "payload": {"goal": "替换测试", "constraints": ["安全"]}}],
            [{"step_id": "s_bld", "capability_id": "builder/assemble@1",
              "payload": {"goal": "替换测试"}}],
            [{"step_id": "s_run", "capability_id": "run/execute@1",
              "payload": {"goal": "替换测试"}}],
        ]
        first = self.coordinator.start(
            organization_id="org-1", workflow_id="wf-rep-1", stages=stages
        )
        self.federation.replace(
            BuilderDomain(provider_id="builder-swap-v2", version="2.1.0",
                          experience_port=self.experience)
        )
        second = self.coordinator.start(
            organization_id="org-1", workflow_id="wf-rep-2", stages=stages
        )
        self.assertEqual((first.state, second.state), ("completed", "completed"))
        self.assertEqual(first.outputs_by_step["s_bld"]["assembled_by"], "builder-reference-v1")
        self.assertEqual(second.outputs_by_step["s_bld"]["assembled_by"], "builder-swap-v2")
        self.assertEqual(
            [s["domain"] for s in first.completed_steps],
            [s["domain"] for s in second.completed_steps],
        )


if __name__ == "__main__":
    unittest.main()
