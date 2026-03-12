"""Data models and shared schemas for the Content Prep Agent pipeline."""

from dataclasses import dataclass, field
from enum import Enum
from typing import Optional
import time
import uuid


# --- Enums ---


class Phase(str, Enum):
    RESEARCH = "research"
    OUTLINE = "outline"
    DEMO_CODE = "demo_code"
    SCRIPT_DRAFT = "script_draft"
    SCRIPT_EDIT = "script_edit"


class PhaseStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    WAITING_REVIEW = "waiting_review"
    APPROVED = "approved"
    FAILED = "failed"


# --- Core dataclasses ---


@dataclass
class PhaseResult:
    phase: Phase
    status: PhaseStatus
    output: Optional[dict] = None
    feedback_history: list[str] = field(default_factory=list)
    iterations: int = 0


@dataclass
class TaskClassification:
    topic: str
    scope: str  # "full" | "partial"
    start_phase: Phase
    parameters: dict = field(default_factory=dict)


@dataclass
class PipelineRun:
    run_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    chat_id: str = ""
    classification: Optional[TaskClassification] = None
    current_phase: Optional[Phase] = None
    phase_results: dict[Phase, PhaseResult] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)
    status: str = "active"  # "active" | "completed" | "failed"


@dataclass
class CallbackPayload:
    action: str  # "approve" | "iterate" | "go_back"
    feedback: Optional[str] = None
    target_phase: Optional[str] = None


# --- Phase agent input/output dataclasses ---


# Research Agent
@dataclass
class ResearchInput:
    topic: str
    parameters: dict
    previous_output: Optional[dict] = None
    feedback: Optional[str] = None


@dataclass
class ResearchOutput:
    summary: str
    key_findings: list[str]
    sources: list[dict]  # {"title": str, "url": str, "notes": str}
    technical_details: list[str]
    gaps: list[str]  # Areas where info was insufficient


# Outline Agent
@dataclass
class OutlineInput:
    research: ResearchOutput
    topic: str
    parameters: dict
    previous_output: Optional[dict] = None
    feedback: Optional[str] = None


@dataclass
class OutlineOutput:
    title: str
    sections: list[dict]  # {"heading": str, "talking_points": list[str], "demo_segment": Optional[str]}
    estimated_duration: str
    narrative_arc: str


# Demo Code Agent
@dataclass
class DemoCodeInput:
    outline: OutlineOutput
    topic: str
    parameters: dict
    previous_output: Optional[dict] = None
    feedback: Optional[str] = None


@dataclass
class DemoCodeOutput:
    demos: list[dict]  # {"segment_id": str, "title": str, "code": str, "language": str, "comments": str, "dependencies": list[str], "setup_instructions": str}


# Script Draft Agent
@dataclass
class ScriptDraftInput:
    outline: OutlineOutput
    demo_code: DemoCodeOutput
    topic: str
    parameters: dict
    previous_output: Optional[dict] = None
    feedback: Optional[str] = None


@dataclass
class ScriptDraftOutput:
    title: str
    sections: list[dict]  # {"type": "narration"|"demo"|"transition", "content": str, "speaker_cues": Optional[str], "demo_ref": Optional[str], "visual_notes": Optional[str]}


# Script Edit Agent
@dataclass
class ScriptEditInput:
    draft_script: ScriptDraftOutput
    topic: str
    parameters: dict
    previous_output: Optional[dict] = None
    feedback: Optional[str] = None


@dataclass
class ScriptEditOutput:
    title: str
    sections: list[dict]  # Same structure as ScriptDraftOutput sections
    edit_notes: list[str]  # Summary of changes made
