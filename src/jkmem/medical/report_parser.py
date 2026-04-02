from __future__ import annotations

import re
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from jkmem.graph_store import GraphStore
from jkmem.medical.utils import build_metadata, compact_parts
from jkmem.models import (
    Document,
    DocumentType,
    Encounter,
    MemoryMetadata,
    Observation,
    ObservationCategory,
    PatientProfile,
    SourceType,
)


_VALUE_RE = re.compile(r"(?P<value>[<>≤≥]?\s*-?\d+(?:\.\d+)?)\s*(?P<unit>.*)")
_LINE_RE = re.compile(r"^\s*(?P<name>[^:：]+?)\s*[:：]\s*(?P<value>.+?)\s*$")
_REF_RANGE_RE = re.compile(r"(?:参考范围|ref(?:erence)?(?:\s*range)?)\s*[:：]?\s*(?P<range>[^;；]+)", re.IGNORECASE)
_IMAGING_HINTS = ("ct", "mri", "超声", "x光", "影像", "b超")
_VITAL_HINTS = ("血压", "心率", "体温", "脉搏", "呼吸", "spo2")
_NOTE_HINTS = ("结论", "意见", "备注", "impression", "comment", "note")


def _infer_category(name: str) -> ObservationCategory:
    lowered = name.lower()
    if any(hint in lowered for hint in _IMAGING_HINTS):
        return ObservationCategory.IMAGING
    if any(hint in lowered for hint in _VITAL_HINTS):
        return ObservationCategory.VITAL
    if any(hint in lowered for hint in _NOTE_HINTS):
        return ObservationCategory.NOTE
    return ObservationCategory.LAB


class ReportParser:
    def parse(
        self,
        *,
        report_text: str,
        patient_id: str,
        encounter_id: Optional[str] = None,
        document_id: Optional[str] = None,
        doc_type: DocumentType = DocumentType.LAB,
        source_uri: Optional[str] = None,
        extracted_at: Optional[datetime] = None,
    ) -> Tuple[Document, List[Observation]]:
        document_id = document_id or str(uuid.uuid4())
        observations: List[Observation] = []

        for line in report_text.splitlines():
            line = line.strip()
            if not line:
                continue
            line_match = _LINE_RE.match(line)
            if not line_match:
                continue

            name = line_match.group("name").strip()
            raw_value = line_match.group("value").strip()
            if not name or not raw_value:
                continue

            ref_range = None
            ref_match = _REF_RANGE_RE.search(raw_value)
            if ref_match:
                ref_range = ref_match.group("range").strip()
                raw_value = _REF_RANGE_RE.sub("", raw_value).strip(" ;；")

            match = _VALUE_RE.match(raw_value)
            value = raw_value
            value_numeric = None
            unit = None
            if match:
                value = match.group("value").strip()
                unit = match.group("unit").strip() or None
                try:
                    numeric_raw = value.lstrip("<>≤≥ ").strip()
                    value_numeric = float(numeric_raw)
                except ValueError:
                    value_numeric = None
            observations.append(
                Observation(
                    observation_id=str(uuid.uuid4()),
                    patient_id=patient_id,
                    encounter_id=encounter_id,
                    category=_infer_category(name),
                    name=name,
                    value=value,
                    value_numeric=value_numeric,
                    unit=unit,
                    reference_range=ref_range,
                    observed_at=extracted_at,
                    metadata=MemoryMetadata(
                        patient_id=patient_id,
                        encounter_id=encounter_id,
                        source_type=SourceType.REPORT,
                        source_id=document_id,
                    ),
                )
            )

        summary = report_text.strip()[:500] if report_text else None
        document = Document(
            document_id=document_id,
            patient_id=patient_id,
            encounter_id=encounter_id,
            doc_type=doc_type,
            title=f"{doc_type.value} report",
            summary=summary,
            source_uri=source_uri,
            extracted_at=extracted_at,
            metadata=MemoryMetadata(
                patient_id=patient_id,
                encounter_id=encounter_id,
                source_type=SourceType.REPORT,
                source_id=document_id,
            ),
        )

        return document, observations


class ReportService:
    def __init__(self, memory_backend: Any, graph_store: Optional[GraphStore] = None) -> None:
        self._memory = memory_backend
        self._graph = graph_store
        self._parser = ReportParser()

    def parse_and_store(
        self,
        *,
        user_id: str,
        report_text: str,
        patient_id: str,
        encounter_id: Optional[str] = None,
        document_id: Optional[str] = None,
        doc_type: DocumentType = DocumentType.LAB,
        source_uri: Optional[str] = None,
        extracted_at: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        document, observations = self._parser.parse(
            report_text=report_text,
            patient_id=patient_id,
            encounter_id=encounter_id,
            document_id=document_id,
            doc_type=doc_type,
            source_uri=source_uri,
            extracted_at=extracted_at,
        )

        if self._graph:
            self._graph.add_patient(PatientProfile(patient_id=patient_id), user_id=user_id)
            if encounter_id:
                self._graph.add_encounter(
                    Encounter(
                        encounter_id=encounter_id,
                        patient_id=patient_id,
                        encounter_type="report_import",
                        start_time=extracted_at,
                        metadata=MemoryMetadata(
                            patient_id=patient_id,
                            encounter_id=encounter_id,
                            source_type=SourceType.REPORT,
                            source_id=document.document_id,
                            created_at=extracted_at,
                        ),
                    ),
                    user_id=user_id,
                )
            self._graph.add_document(document, user_id=user_id)
            for observation in observations:
                self._graph.add_observation(observation, user_id=user_id)

        stored = {"document_id": document.document_id, "observations": len(observations)}

        doc_metadata = build_metadata(
            user_id=user_id,
            patient_id=patient_id,
            encounter_id=encounter_id,
            source_type=SourceType.REPORT,
            source_id=document.document_id,
        )
        doc_summary = compact_parts(
            [
                f"doc_type={document.doc_type.value}",
                f"title={document.title}" if document.title else None,
                f"summary={document.summary}" if document.summary else None,
            ]
        )
        self._memory.add(
            [{"role": "assistant", "content": f"ReportDocument: {doc_summary}"}],
            user_id=user_id,
            metadata=doc_metadata,
            infer=False,
        )

        for observation in observations:
            obs_summary = compact_parts(
                [
                    f"name={observation.name}",
                    f"category={observation.category.value}",
                    f"value={observation.value}" if observation.value else None,
                    f"value_numeric={observation.value_numeric}" if observation.value_numeric is not None else None,
                    f"unit={observation.unit}" if observation.unit else None,
                    f"reference_range={observation.reference_range}" if observation.reference_range else None,
                ]
            )
            obs_metadata = build_metadata(
                user_id=user_id,
                patient_id=patient_id,
                encounter_id=encounter_id,
                source_type=SourceType.REPORT,
                source_id=observation.observation_id,
            )
            self._memory.add(
                [{"role": "assistant", "content": f"ReportObservation: {obs_summary}"}],
                user_id=user_id,
                metadata=obs_metadata,
                infer=False,
            )

        return stored
