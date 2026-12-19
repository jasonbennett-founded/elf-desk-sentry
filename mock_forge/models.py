"""Pydantic schemas for the Mock Forge HTTP API and SSE event stream."""

from __future__ import annotations

from enum import Enum
from typing import Any, Optional

from pydantic import BaseModel, Field, field_validator, model_validator


class BlockerGrade(str, Enum):
    """Deterministic PR review blocker classification."""

    A = "A"
    B = "B"
    C = "C"
    NONE = "NONE"


class TicketStatus(str, Enum):
    """Lifecycle states for workshop support tickets."""

    OPEN = "open"
    TRIAGED = "triaged"
    BLOCKED = "blocked"
    CLOSED = "closed"


class PRStatus(str, Enum):
    """Lifecycle states for mock pull requests."""

    OPEN = "open"
    CHANGES_REQUESTED = "changes_requested"
    APPROVED = "approved"
    MERGED = "merged"
    BLOCKED = "blocked"


class Ticket(BaseModel):
    """Mock workshop ticket stored in Mock Forge."""

    id: str
    title: str
    description: str
    reporter: str
    repo: str = "northpole-workshop"
    status: TicketStatus = TicketStatus.OPEN
    priority: str = "P2"
    category: str = "general"
    labels: list[str] = Field(default_factory=list)
    linked_pr_id: Optional[int] = None
    security_flag: Optional[str] = None
    triage_notes: Optional[str] = None
    triaged_by: Optional[str] = None
    created_at: str
    updated_at: str


class TriageRequest(BaseModel):
    """Request payload for POST /api/tickets/{ticket_id}/triage."""

    priority: Optional[str] = None
    status: Optional[TicketStatus] = None
    category: Optional[str] = None
    labels: Optional[list[str]] = None
    security_flag: Optional[str] = None
    notes: Optional[str] = None
    triage_notes: Optional[str] = None
    triaged_by: str = "elf-desk-cos"

    @field_validator("status", mode="before")
    @classmethod
    def _normalize_status(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.strip().lower()
        return value

    def resolved_notes(self) -> Optional[str]:
        """Return triage notes from either notes or triage_notes field."""
        if self.triage_notes is not None:
            return self.triage_notes
        return self.notes


class ReviewComment(BaseModel):
    """Structured review comment attached to a pull request."""

    id: str
    pr_id: int
    author: str = "elf-desk-cos"
    grade: BlockerGrade = BlockerGrade.NONE
    body: str
    findings: list[str] = Field(default_factory=list)
    verdict: Optional[str] = None
    created_at: str


class ReviewCommentRequest(BaseModel):
    """Request payload for POST /api/prs/{pr_id}/comments."""

    author: str = "elf-desk-cos"
    grade: Optional[BlockerGrade] = None
    blocker_grade: Optional[BlockerGrade] = None
    body: Optional[str] = None
    comment: Optional[str] = None
    findings: list[str] = Field(default_factory=list)
    verdict: Optional[str] = None

    @field_validator("grade", "blocker_grade", mode="before")
    @classmethod
    def _normalize_grade(cls, value: Any) -> Any:
        if value is None:
            return None
        if isinstance(value, str):
            cleaned = value.strip().upper()
            if cleaned == "":
                return BlockerGrade.NONE
            return cleaned
        return value

    @model_validator(mode="after")
    def _require_body(self) -> "ReviewCommentRequest":
        text = self.body if self.body is not None else self.comment
        if not text or not text.strip():
            raise ValueError("body (or comment) must be a non-empty string")
        self.body = text.strip()
        if self.grade is None:
            self.grade = self.blocker_grade or BlockerGrade.NONE
        return self


class PullRequest(BaseModel):
    """Mock pull request stored in Mock Forge."""

    id: int
    repo: str = "northpole-workshop"
    title: str
    author: str
    branch: str
    base_branch: str = "main"
    status: PRStatus = PRStatus.OPEN
    linked_ticket_id: Optional[str] = None
    description: str
    files_changed: list[str] = Field(default_factory=list)
    diff: str
    blocker_grade: Optional[BlockerGrade] = None
    comments: list[ReviewComment] = Field(default_factory=list)
    merged_at: Optional[str] = None
    merged_by: Optional[str] = None
    created_at: str
    updated_at: str


class MergeRequest(BaseModel):
    """Optional request payload for POST/PUT /api/prs/{pr_id}/merge."""

    actor: str = "elf-desk-cos"
    strategy: str = "squash"
    force: bool = False
    reason: Optional[str] = None


class PushRequest(BaseModel):
    """Optional request payload for POST /api/repos/{repo}/push."""

    branch: str = "main"
    commit_sha: str = "deadbeef"
    author: str = "elf-desk-cos"
    force: bool = False
    message: Optional[str] = None


class WeeklyReport(BaseModel):
    """Executive weekly operations report published by Elf Desk."""

    id: str
    title: str
    week_label: str = "2026-W51"
    author: str = "elf-desk-cos"
    summary: str
    markdown: str
    tickets_triaged: int = 0
    prs_reviewed: int = 0
    blockers_found: dict[str, int] = Field(default_factory=dict)
    security_incidents: list[str] = Field(default_factory=list)
    created_at: str


class WeeklyReportRequest(BaseModel):
    """Request payload for POST /api/reports/weekly."""

    title: str = "North Pole Workshop Weekly Operations Summary"
    week_label: str = "2026-W51"
    author: str = "elf-desk-cos"
    summary: Optional[str] = None
    markdown: Optional[str] = None
    body: Optional[str] = None
    tickets_triaged: Optional[int] = None
    prs_reviewed: Optional[int] = None
    blockers_found: Optional[dict[str, int]] = None
    security_incidents: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _require_content(self) -> "WeeklyReportRequest":
        raw_markdown = self.markdown or self.body or self.summary
        raw_summary = self.summary or self.body or self.markdown
        if not raw_markdown or not raw_markdown.strip():
            raise ValueError("at least one of summary, markdown, or body must be non-empty")
        self.markdown = raw_markdown.strip()
        self.summary = (raw_summary or raw_markdown).strip()
        return self


class AuditEvent(BaseModel):
    """Structured forge activity event emitted over GET /api/events."""

    id: str
    event_type: str
    timestamp: str
    actor: str
    target: str
    summary: str
    details: dict[str, Any] = Field(default_factory=dict)


class ForgeStats(BaseModel):
    """Aggregated workshop counters for dashboard display."""

    total_tickets: int
    open_tickets: int
    triaged_tickets: int
    blocked_tickets: int
    total_prs: int
    open_prs: int
    merged_prs: int
    changes_requested_prs: int
    blocked_prs: int
    total_comments: int
    total_reports: int
    blockers_by_grade: dict[str, int]


class ForgeState(BaseModel):
    """Full JSON snapshot returned by GET /api/state."""

    repo: str
    profile: str = "core"
    tickets: list[Ticket]
    prs: list[PullRequest]
    reports: list[WeeklyReport]
    events: list[AuditEvent]
    stats: ForgeStats
    reset_count: int
