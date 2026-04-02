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


class _StubAgent:
    def respond(self, message: str, user_id: str = "default", metadata=None, filters=None):
        return {"content": "ok", "memories": [], "graph_context": {}}


@unittest.skipUnless(FASTAPI_AVAILABLE, "fastapi not installed")
class TestServerSecurity(unittest.TestCase):
    def setUp(self) -> None:
        self._old_api_keys = os.environ.get("JKMEM_API_KEYS")
        os.environ["JKMEM_API_KEYS"] = "test-key"
        server.agent = _StubAgent()
        server.memory_backend = object()
        self.client = TestClient(server.app)

    def tearDown(self) -> None:
        if self._old_api_keys is None:
            os.environ.pop("JKMEM_API_KEYS", None)
        else:
            os.environ["JKMEM_API_KEYS"] = self._old_api_keys

    def test_chat_rejects_missing_api_key(self) -> None:
        server.agent = _StubAgent()
        resp = self.client.post("/api/chat", json={"message": "hi"})
        self.assertEqual(resp.status_code, 401)

    def test_chat_accepts_valid_api_key(self) -> None:
        server.agent = _StubAgent()
        resp = self.client.post(
            "/api/chat",
            json={"message": "hi"},
            headers={"x-api-key": "test-key"},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["response"], "ok")

    def test_health_reports_error_when_core_services_are_missing(self) -> None:
        server.agent = None
        server.memory_backend = None

        resp = self.client.get("/health")

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["status"], "error")
        self.assertFalse(resp.json()["agent_initialized"])


if __name__ == "__main__":
    unittest.main()
