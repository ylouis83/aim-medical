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

        results_mismatch = backend.search("remember", user_id="user_1", filters={"patient_id": "other"})
        self.assertEqual(len(results_mismatch.get("results", [])), 0)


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

            mismatch = backend.search(
                "chest pain",
                user_id="user_1",
                filters={"patient_id": "patient_2"},
            )
            self.assertEqual(len(mismatch.get("results", [])), 0)


if __name__ == "__main__":
    unittest.main()
