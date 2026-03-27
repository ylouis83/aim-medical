import os
import tempfile
import unittest

from bootstrap import add_src_path

add_src_path()

from jkmem.memory_backends import InMemoryBackend, SqliteBackend


class TestInMemoryBackend(unittest.TestCase):
    def test_add_and_search(self) -> None:
        backend = InMemoryBackend()
        backend.add(
            [
                {"role": "user", "content": "Hi"},
                {"role": "assistant", "content": "Remember this"},
            ],
            user_id="user_1",
            metadata={"patient_id": "patient_1"},
        )

        results = backend.search("remember", user_id="user_1", filters={"patient_id": "patient_1"})
        self.assertEqual(len(results.get("results", [])), 1)
        self.assertTrue(results["results"][0].get("l0_summary"))
        self.assertGreaterEqual(results["results"][0].get("access_count", 0), 1)

        results_mismatch = backend.search("remember", user_id="user_1", filters={"patient_id": "other"})
        self.assertEqual(len(results_mismatch.get("results", [])), 0)

    def test_add_deduplicates_same_scope(self) -> None:
        backend = InMemoryBackend()
        payload = [{"role": "assistant", "content": "PatientStatement: persistent cough for 3 weeks"}]

        backend.add(payload, user_id="user_1", metadata={"patient_id": "patient_1"})
        second = backend.add(payload, user_id="user_1", metadata={"patient_id": "patient_1"})

        self.assertEqual(second.get("duplicates"), 1)
        stats = backend.stats(user_id="user_1")
        self.assertEqual(stats["stats"]["total"], 1)
        self.assertEqual(stats["stats"]["duplicates_prevented"], 1)


class TestSqliteBackend(unittest.TestCase):
    def test_add_and_search_with_filters(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            backend = SqliteBackend(path=os.path.join(tmpdir, "mem.db"))
            backend.add(
                [{"role": "assistant", "content": "PatientStatement: chest pain for 2 days"}],
                user_id="user_1",
                metadata={"patient_id": "patient_1", "encounter_id": "enc_1"},
            )
            backend.add(
                [{"role": "assistant", "content": "PatientStatement: no allergies"}],
                user_id="user_1",
                metadata={"patient_id": "patient_2", "encounter_id": "enc_2"},
            )

            filtered = backend.search(
                "chest pain",
                user_id="user_1",
                filters={"patient_id": "patient_1"},
            )
            self.assertEqual(len(filtered.get("results", [])), 1)
            self.assertEqual(filtered["results"][0].get("patient_id"), "patient_1")
            self.assertTrue(filtered["results"][0].get("l1_summary"))
            self.assertGreater(filtered["results"][0].get("hotness_score", 0.0), 0.0)

            mismatch = backend.search(
                "chest pain",
                user_id="user_1",
                filters={"patient_id": "patient_2"},
            )
            self.assertEqual(len(mismatch.get("results", [])), 0)

    def test_sqlite_dedup_recent_and_stats(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            backend = SqliteBackend(path=os.path.join(tmpdir, "mem.db"))
            payload = [{"role": "assistant", "content": "ReportObservation: name=Hemoglobin; category=lab; value=12.3; unit=g/dL"}]

            backend.add(
                payload,
                user_id="user_1",
                metadata={"patient_id": "patient_1", "encounter_id": "enc_1"},
            )
            second = backend.add(
                payload,
                user_id="user_1",
                metadata={"patient_id": "patient_1", "encounter_id": "enc_1"},
            )

            self.assertEqual(second.get("duplicates"), 1)

            recent = backend.list_recent(user_id="user_1", filters={"patient_id": "patient_1"})
            self.assertEqual(len(recent.get("results", [])), 1)
            self.assertEqual(recent["results"][0].get("state"), "active")
            self.assertIn("Hemoglobin", recent["results"][0].get("l0_summary", ""))

            stats = backend.stats(user_id="user_1", filters={"patient_id": "patient_1"})
            self.assertEqual(stats["stats"]["total"], 1)
            self.assertEqual(stats["stats"]["duplicates_prevented"], 1)
            self.assertEqual(stats["stats"]["tiers"]["l0_ready"], 1)
            self.assertEqual(stats["stats"]["scopes"]["patients"], 1)

            maintenance = backend.run_maintenance(user_id="user_1", filters={"patient_id": "patient_1"})
            self.assertIn("updated", maintenance)
            self.assertEqual(maintenance["stats"]["total"], 1)


if __name__ == "__main__":
    unittest.main()
