import unittest

from bootstrap import add_src_path

add_src_path()

from jkmem.agent import MemoryAgent
from jkmem.memory_backends import InMemoryBackend


def _stub_llm(system_prompt: str, user_message: str) -> str:
    return "ok"


class TestAgentE2E(unittest.TestCase):
    def test_agent_roundtrip(self) -> None:
        backend = InMemoryBackend()
        agent = MemoryAgent(backend, _stub_llm)

        response = agent.respond("Hello", user_id="user_1")
        self.assertEqual(response["content"], "ok")

    def test_clinician_prompt_is_not_persisted_as_patient_statement(self) -> None:
        backend = InMemoryBackend()
        agent = MemoryAgent(backend, _stub_llm)

        agent.respond(
            "What medications is patient_1 taking?",
            user_id="doctor_1",
            metadata={"patient_id": "patient_1", "actor_role": "clinician"},
        )

        results = backend.list_recent(user_id="doctor_1", filters={"patient_id": "patient_1"})
        self.assertEqual(len(results.get("results", [])), 0)

    def test_patient_prompt_can_be_persisted_when_explicitly_marked(self) -> None:
        backend = InMemoryBackend()
        agent = MemoryAgent(backend, _stub_llm)

        agent.respond(
            "I have had chest pain for two days",
            user_id="patient_user",
            metadata={"patient_id": "patient_1", "actor_role": "patient"},
        )

        results = backend.search("chest pain", user_id="patient_user", filters={"patient_id": "patient_1"})
        self.assertEqual(len(results.get("results", [])), 1)
        self.assertEqual(results["results"][0]["actor_role"], "patient")


if __name__ == "__main__":
    unittest.main()
