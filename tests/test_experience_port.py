from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest

from duomit.errors import DuomitError
from duomit.experience_port import AgentExperienceAdapter, ReferenceExperienceStore


class ExperiencePortTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1] / "build" / "tmp"
        root.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=root)
        self.addCleanup(self.temp.cleanup)
        self.now = datetime(2026, 12, 1, 14, 0, tzinfo=timezone.utc)
        self.store = ReferenceExperienceStore(
            Path(self.temp.name) / "experience.sqlite3", clock=lambda: self.now
        )
        self.addCleanup(self.store.close)

    def test_unverified_completion_never_creates_candidate_and_lifecycle_is_strict(self):
        run1 = self.store.start_run("org-1", "need", "need/clarify@1", "Clarify delivery goal")
        self.assertTrue(self.store.select_advice(run1).abstained)
        unverified = self.store.complete_run(
            run1, verified_success=False, result_summary="Returned without verification",
            candidate_delta={"rule": "should_not_persist"},
        )
        self.assertIsNone(unverified["candidate_experience_id"])
        self.assertEqual(self.store.list_experiences("org-1", "need"), [])

        run2 = self.store.start_run("org-1", "need", "need/clarify@1", "Clarify delivery goal")
        self.store.observe(run2, "need.checked", {"fields": 3})
        self.store.record_feedback(run2, accepted=True, note="Human confirmed constraints")
        verified = self.store.complete_run(
            run2, verified_success=True, result_summary="Verified goal",
            candidate_delta={"rule": "require_explicit_constraints"},
        )
        exp_id = verified["candidate_experience_id"]
        self.assertIsNotNone(exp_id)
        # Candidate cannot be directly activated before validation.
        with self.assertRaises(DuomitError) as err:
            self.store.activate_experience("org-1", "need", exp_id)
        self.assertEqual(err.exception.code, "CONFLICT")
        # Candidate is not yet returned as active advice.
        run3 = self.store.start_run("org-1", "need", "need/clarify@1", "Next goal")
        self.assertTrue(self.store.select_advice(run3).abstained)

        validated = self.store.validate_candidate("org-1", "need", exp_id, passed=True)
        self.assertEqual(validated.state, "validated")
        active = self.store.activate_experience("org-1", "need", exp_id)
        self.assertEqual(active.state, "active")

        advice = self.store.select_advice(run3)
        self.assertFalse(advice.abstained)
        self.assertEqual(advice.items[0]["experience_id"], exp_id)

        # Other domains cannot see 'need' domain experiences.
        builder_run = self.store.start_run("org-1", "builder", "builder/assemble@1", "Build")
        self.assertTrue(self.store.select_advice(builder_run).abstained)
        self.assertEqual(self.store.list_experiences("org-1", "builder"), [])

        # Quarantine removes experience from active selection immediately.
        quarantined = self.store.quarantine_experience(
            "org-1", "need", exp_id, reason="Regression detected"
        )
        self.assertEqual(quarantined.state, "quarantined")
        self.assertTrue(self.store.select_advice(run3).abstained)

    def test_portable_package_export_verifies_checksum_and_mounts_in_quarantine(self):
        run = self.store.start_run("org-1", "builder", "builder/assemble@1", "Assemble spec")
        done = self.store.complete_run(
            run, verified_success=True, result_summary="Verified assembly",
            candidate_delta={"gate": "contract_check"},
        )
        exp_id = done["candidate_experience_id"]
        self.store.validate_candidate("org-1", "builder", exp_id, passed=True)
        self.store.activate_experience("org-1", "builder", exp_id)

        pkg = self.store.export_package(
            "org-1", "builder", name="builder-patterns", version="1.0.0", publisher="org-1"
        )
        self.assertEqual((pkg["format"], len(pkg["entries"])), ("duomit.exp/1", 1))

        # Tampering with package payload must fail checksum verification.
        tampered = {**pkg, "publisher": "attacker"}
        with self.assertRaises(DuomitError) as err:
            self.store.mount_package(
                "org-2", "builder", tampered,
                registered_capabilities={"builder/assemble@1"},
            )
        self.assertEqual(err.exception.code, "INTEGRITY_ERROR")

        # Mounting into another org checks capability bindings and always starts quarantined.
        report = self.store.mount_package(
            "org-2", "builder", pkg,
            registered_capabilities={"builder/assemble@1"},
        )
        self.assertEqual((report["mounted_count"], report["initial_state"]), (1, "quarantined"))
        self.assertEqual(self.store.list_experiences("org-2", "builder", state="active"), [])
        self.assertEqual(
            len(self.store.list_experiences("org-2", "builder", state="quarantined")), 1
        )

    def test_agent_experience_adapter_fails_cleanly_when_optional_package_absent(self):
        try:
            import agent_experience  # noqa: F401
        except ImportError:
            with self.assertRaises(DuomitError) as err:
                AgentExperienceAdapter(Path(self.temp.name) / "ae")
            self.assertEqual(err.exception.code, "DEPENDENCY_UNAVAILABLE")


if __name__ == "__main__":
    unittest.main()
