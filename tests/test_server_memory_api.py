import os
import unittest

from bootstrap import add_src_path

add_src_path()

try:
    from fastapi.testclient import TestClient
    import jkmem.server as server

    FASTAPI_AVAILABLE = True
except Exception:
    FASTAPI_AVAILABLE = False
    TestClient = None
    server = None


class _StubMemoryBackend:
    def search(self, query: str, user_id: str = "default", limit: int = 10, filters=None):
        return {
            "results": [
                {
                    "id": 1,
                    "user_id": user_id,
                    "memory": f"PatientStatement: {query}",
                    "l0_summary": f"Patient reports {query}",
                    "l1_summary": query,
                    "state": "active",
                }
            ][:limit]
        }

    def list_recent(self, user_id: str = "default", limit: int = 20, filters=None, state=None):
        return {
            "results": [
                {
                    "id": 1,
                    "user_id": user_id,
                    "memory": "ReportObservation: name=Hemoglobin; value=12.3",
                    "state": state or "active",
                }
            ][:limit]
        }

    def stats(self, user_id: str = "default", filters=None):
        return {
            "stats": {
                "total": 1,
                "states": {"active": 1, "cold": 0, "archived": 0},
                "tiers": {"l0_ready": 1, "l1_ready": 1},
                "scopes": {"patients": 1, "encounters": 0},
                "duplicates_prevented": 0,
                "avg_hotness": 1.0,
                "hottest_score": 1.0,
            }
        }

    def run_maintenance(self, user_id: str = "default", filters=None):
        return {"updated": 1, "stats": self.stats(user_id=user_id, filters=filters)["stats"]}


@unittest.skipUnless(FASTAPI_AVAILABLE, "fastapi not installed")
class TestServerMemoryApi(unittest.TestCase):
    def setUp(self) -> None:
        self._old_api_keys = os.environ.get("JKMEM_API_KEYS")
        os.environ["JKMEM_API_KEYS"] = "test-key"
        server.memory_backend = _StubMemoryBackend()
        self.client = TestClient(server.app)

    def tearDown(self) -> None:
        if self._old_api_keys is None:
            os.environ.pop("JKMEM_API_KEYS", None)
        else:
            os.environ["JKMEM_API_KEYS"] = self._old_api_keys

    def test_memory_search_endpoint(self) -> None:
        response = self.client.post(
            "/api/memory/search",
            json={"query": "chest pain", "user_id": "user_1", "limit": 5},
            headers={"x-api-key": "test-key"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()["results"]), 1)
        self.assertEqual(response.json()["results"][0]["user_id"], "user_1")

    def test_memory_stats_endpoint(self) -> None:
        response = self.client.get(
            "/api/memory/stats",
            params={"user_id": "user_1", "patient_id": "patient_1"},
            headers={"x-api-key": "test-key"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["stats"]["total"], 1)

    def test_memory_maintenance_endpoint(self) -> None:
        response = self.client.post(
            "/api/memory/maintenance",
            json={"user_id": "user_1", "filters": {"patient_id": "patient_1"}},
            headers={"x-api-key": "test-key"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["updated"], 1)


if __name__ == "__main__":
    unittest.main()
