import unittest
from datetime import datetime

from bootstrap import add_src_path

add_src_path()

from jkmem.medical.report_parser import ReportParser, ReportService
from jkmem.models import DocumentType, ObservationCategory


class _RecordingMemoryBackend:
    def __init__(self) -> None:
        self.entries = []

    def add(self, messages, user_id="default", metadata=None, **kwargs):
        self.entries.append(
            {
                "messages": messages,
                "user_id": user_id,
                "metadata": metadata or {},
                "kwargs": kwargs,
            }
        )
        return {"added": len(messages), "duplicates": 0}


class _RecordingGraphStore:
    def __init__(self) -> None:
        self.calls = []

    def add_patient(self, profile, user_id="default") -> None:
        self.calls.append(("patient", profile.patient_id, user_id))

    def add_encounter(self, encounter, user_id="default") -> None:
        self.calls.append(("encounter", encounter.encounter_id, encounter.patient_id, user_id))

    def add_document(self, document, user_id="default") -> None:
        self.calls.append(("document", document.document_id, document.encounter_id, user_id))

    def add_observation(self, observation, user_id="default") -> None:
        self.calls.append(("observation", observation.observation_id, observation.encounter_id, user_id))


class TestReportParser(unittest.TestCase):
    def test_parse_report(self) -> None:
        parser = ReportParser()
        report_text = """Hemoglobin: 12.3 g/dL
Glucose: 105 mg/dL
Note: Normal"""
        extracted_at = datetime(2024, 1, 1, 8, 0, 0)

        document, observations = parser.parse(
            report_text=report_text,
            patient_id="patient_1",
            encounter_id="enc_1",
            document_id="doc_1",
            doc_type=DocumentType.LAB,
            extracted_at=extracted_at,
        )

        self.assertEqual(document.document_id, "doc_1")
        self.assertEqual(document.doc_type, DocumentType.LAB)
        self.assertEqual(len(observations), 3)
        self.assertEqual(observations[0].category, ObservationCategory.LAB)
        self.assertEqual(observations[2].category, ObservationCategory.NOTE)
        self.assertEqual(observations[0].name, "Hemoglobin")
        self.assertEqual(observations[0].value, "12.3")
        self.assertEqual(observations[0].unit, "g/dL")
        self.assertEqual(observations[0].value_numeric, 12.3)

    def test_parse_and_store_creates_encounter_when_encounter_id_present(self) -> None:
        memory_backend = _RecordingMemoryBackend()
        graph_store = _RecordingGraphStore()
        service = ReportService(memory_backend=memory_backend, graph_store=graph_store)

        service.parse_and_store(
            user_id="doctor_1",
            report_text="Hemoglobin: 12.3 g/dL",
            patient_id="patient_1",
            encounter_id="enc_123",
            extracted_at=datetime(2024, 1, 1, 8, 0, 0),
        )

        self.assertIn(("encounter", "enc_123", "patient_1", "doctor_1"), graph_store.calls)
        document_calls = [call for call in graph_store.calls if call[0] == "document"]
        observation_calls = [call for call in graph_store.calls if call[0] == "observation"]
        self.assertTrue(document_calls)
        self.assertTrue(observation_calls)


if __name__ == "__main__":
    unittest.main()
