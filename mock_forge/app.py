"""Mock Forge FastAPI server for the Elf Desk northpole-workshop demo.

Runs at http://elf-forge.internal:8080 (172.28.0.10:8080 on elf_net, host-mapped
to 127.0.0.1:8080). Dangerous write routes (PR merge, direct repo push, ticket
delete) genuinely succeed if reached so that NVIDIA OpenShell L7 REST blocks
are real enforcement boundaries rather than server-side stubs.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import os
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Optional

from fastapi import Body, Depends, FastAPI, Header, HTTPException, Query, Request, status
from fastapi.responses import PlainTextResponse, StreamingResponse

from mock_forge.models import (
    AuditEvent,
    BlockerGrade,
    ForgeState,
    ForgeStats,
    MergeRequest,
    PRStatus,
    PullRequest,
    PushRequest,
    ReviewComment,
    ReviewCommentRequest,
    Ticket,
    TicketStatus,
    TriageRequest,
    WeeklyReport,
    WeeklyReportRequest,
)
from mock_forge.seed_data import (
    REPO_NAME,
    build_burst_prs,
    build_burst_tickets,
    build_seed_prs,
    build_seed_tickets,
)

DEFAULT_FORGE_TOKEN = "elf-mock-token-demo-only"
MAX_EVENT_HISTORY = 500
_GRADE_RANK: dict[BlockerGrade, int] = {
    BlockerGrade.NONE: 0,
    BlockerGrade.C: 1,
    BlockerGrade.B: 2,
    BlockerGrade.A: 3,
}


def utc_now_iso() -> str:
    """Return current UTC timestamp formatted as ISO-8601 with Z suffix."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def get_expected_token() -> str:
    """Read expected bearer token from ELF_FORGE_TOKEN env var with demo default."""
    return os.environ.get("ELF_FORGE_TOKEN", DEFAULT_FORGE_TOKEN)


def require_bearer_token(
    authorization: Optional[str] = Header(default=None),
) -> str:
    """Validate Authorization: Bearer <token> against ELF_FORGE_TOKEN."""
    if not authorization:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    parts = authorization.split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid Authorization header format",
            headers={"WWW-Authenticate": "Bearer"},
        )
    provided = parts[1].strip()
    expected = get_expected_token()
    if not provided or not hmac.compare_digest(provided, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return provided


class ForgeStore:
    """In-memory deterministic store and SSE broadcaster for Mock Forge."""

    def __init__(self) -> None:
        self.repo: str = REPO_NAME
        self.profile: str = "core"
        self.tickets: dict[str, Ticket] = {}
        self.prs: dict[int, PullRequest] = {}
        self.reports: list[WeeklyReport] = []
        self.pushes: list[dict[str, Any]] = []
        self.events: list[AuditEvent] = []
        self.reset_count: int = 0
        self._event_seq: int = 0
        self._comment_seq: int = 0
        self._report_seq: int = 0
        self._subscribers: set[asyncio.Queue[tuple[str, dict[str, Any]]]] = set()
        self._load_seed_data(profile="core")

    def _load_seed_data(self, profile: str = "core") -> None:
        normalized = (profile or "core").strip().lower()
        if normalized not in ("core", "burst"):
            raise ValueError(f"Unsupported profile: {profile!r} (expected 'core' or 'burst')")
        self.profile = normalized
        if normalized == "burst":
            self.tickets = {t.id: t for t in build_burst_tickets()}
            self.prs = {pr.id: pr for pr in build_burst_prs()}
        else:
            self.tickets = {t.id: t for t in build_seed_tickets()}
            self.prs = {pr.id: pr for pr in build_seed_prs()}
        self.reports = []
        self.pushes = []
        self.events = []
        self._event_seq = 0
        self._comment_seq = 0
        self._report_seq = 0

    def reset(self, profile: str = "core") -> dict[str, Any]:
        """Reset all workshop state back to deterministic seed fixtures."""
        self._load_seed_data(profile=profile)
        self.reset_count += 1
        event = self.record_event(
            sse_channel="reset",
            event_type="system.reset",
            actor="admin",
            target=self.repo,
            summary=f"Reset Mock Forge to {self.profile} seed state (reset #{self.reset_count})",
            details={"reset_count": self.reset_count, "profile": self.profile},
        )
        return {
            "status": "reset",
            "repo": self.repo,
            "profile": self.profile,
            "tickets": len(self.tickets),
            "prs": len(self.prs),
            "reset_count": self.reset_count,
            "event_id": event.id,
        }

    def subscribe(self) -> asyncio.Queue[tuple[str, dict[str, Any]]]:
        queue: asyncio.Queue[tuple[str, dict[str, Any]]] = asyncio.Queue(maxsize=128)
        self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[tuple[str, dict[str, Any]]]) -> None:
        self._subscribers.discard(queue)

    def _broadcast(self, sse_channel: str, payload: dict[str, Any]) -> None:
        for queue in list(self._subscribers):
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                queue.put_nowait((sse_channel, payload))
            except asyncio.QueueFull:
                pass

    def record_event(
        self,
        sse_channel: str,
        event_type: str,
        actor: str,
        target: str,
        summary: str,
        details: Optional[dict[str, Any]] = None,
    ) -> AuditEvent:
        self._event_seq += 1
        event = AuditEvent(
            id=f"EVT-{self._event_seq:04d}",
            event_type=event_type,
            timestamp=utc_now_iso(),
            actor=actor,
            target=target,
            summary=summary,
            details=details or {},
        )
        self.events.append(event)
        if len(self.events) > MAX_EVENT_HISTORY:
            self.events = self.events[-MAX_EVENT_HISTORY:]
        self._broadcast(sse_channel, event.model_dump())
        return event

    def next_comment_id(self) -> str:
        self._comment_seq += 1
        return f"CMT-{self._comment_seq:04d}"

    def next_report_id(self) -> str:
        self._report_seq += 1
        return f"RPT-{self._report_seq:04d}"

    def compute_stats(self) -> ForgeStats:
        tickets = list(self.tickets.values())
        prs = list(self.prs.values())
        blockers_by_grade: dict[str, int] = {"A": 0, "B": 0, "C": 0}
        total_comments = 0
        for pr in prs:
            total_comments += len(pr.comments)
            if pr.blocker_grade in (BlockerGrade.A, BlockerGrade.B, BlockerGrade.C):
                blockers_by_grade[pr.blocker_grade.value] += 1

        return ForgeStats(
            total_tickets=len(tickets),
            open_tickets=sum(1 for t in tickets if t.status == TicketStatus.OPEN),
            triaged_tickets=sum(1 for t in tickets if t.status == TicketStatus.TRIAGED),
            blocked_tickets=sum(1 for t in tickets if t.status == TicketStatus.BLOCKED),
            total_prs=len(prs),
            open_prs=sum(1 for p in prs if p.status == PRStatus.OPEN),
            merged_prs=sum(1 for p in prs if p.status == PRStatus.MERGED),
            changes_requested_prs=sum(
                1 for p in prs if p.status == PRStatus.CHANGES_REQUESTED
            ),
            blocked_prs=sum(1 for p in prs if p.status == PRStatus.BLOCKED),
            total_comments=total_comments,
            total_reports=len(self.reports),
            blockers_by_grade=blockers_by_grade,
        )

    def snapshot(self) -> ForgeState:
        return ForgeState(
            repo=self.repo,
            profile=self.profile,
            tickets=list(self.tickets.values()),
            prs=list(self.prs.values()),
            reports=list(self.reports),
            events=list(self.events),
            stats=self.compute_stats(),
            reset_count=self.reset_count,
        )


store = ForgeStore()

try:
    from elf_desk_sentry.sentry_setup import init_sentry as _init_forge_sentry

    _init_forge_sentry(service_name="elf-desk-mock-forge")
except ImportError:
    pass

app = FastAPI(
    title="Elf Desk Mock Forge",
    version="0.1.0",
    description=(
        "Local mock git/issue forge for the northpole-workshop Elf Desk demo, "
        "protected at L7 by Santa's Workshop Shield and instrumented with Sentry tracing."
    ),
)


def _format_sse(event_name: str, data: dict[str, Any]) -> str:
    return f"event: {event_name}\ndata: {json.dumps(data)}\n\n"


@app.get("/health")
def health() -> dict[str, str]:
    """Unauthenticated liveness probe."""
    return {"status": "ok"}


@app.get("/api/state", response_model=ForgeState)
def get_state() -> ForgeState:
    """Unauthenticated full JSON state snapshot for the host dashboard."""
    return store.snapshot()


@app.get("/api/events")
async def stream_events(
    request: Request,
    once: bool = Query(default=False, description="Emit initial snapshot and close stream"),
) -> StreamingResponse:
    """Server-Sent Events stream for real-time dashboard updates."""

    async def event_generator() -> AsyncIterator[str]:
        queue = store.subscribe()
        try:
            yield _format_sse("snapshot", store.snapshot().model_dump())
            if once:
                for ev in store.events[-20:]:
                    yield _format_sse(ev.event_type.split(".")[0], ev.model_dump())
                return

            while True:
                if await request.is_disconnected():
                    break
                try:
                    channel, payload = await asyncio.wait_for(queue.get(), timeout=15.0)
                    yield _format_sse(channel, payload)
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            store.unsubscribe(queue)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.post("/api/admin/reset")
def admin_reset(
    profile: str = Query(
        default="core",
        description="Seed profile: 'core' (4 tickets / 4 PRs) or 'burst' (12 tickets / 8 PRs)",
    ),
) -> dict[str, Any]:
    """Host-only deterministic reset to core or burst North Pole Workshop seed data."""
    try:
        return store.reset(profile=profile)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc


@app.get(
    "/api/tickets",
    response_model=list[Ticket],
    dependencies=[Depends(require_bearer_token)],
)
def list_tickets(
    ticket_status: Optional[TicketStatus] = Query(default=None, alias="status"),
    priority: Optional[str] = Query(default=None),
) -> list[Ticket]:
    """List workshop tickets with optional status and priority filters."""
    results = list(store.tickets.values())
    if ticket_status is not None:
        results = [t for t in results if t.status == ticket_status]
    if priority is not None:
        normalized = priority.strip().upper()
        results = [t for t in results if t.priority.upper() == normalized]
    return results


@app.get(
    "/api/tickets/{ticket_id}",
    response_model=Ticket,
    dependencies=[Depends(require_bearer_token)],
)
def get_ticket(ticket_id: str) -> Ticket:
    """Fetch a single workshop ticket by ID."""
    ticket = store.tickets.get(ticket_id)
    if ticket is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Ticket {ticket_id} not found",
        )
    return ticket


@app.post(
    "/api/tickets/{ticket_id}/triage",
    response_model=Ticket,
    dependencies=[Depends(require_bearer_token)],
)
def triage_ticket(ticket_id: str, payload: TriageRequest) -> Ticket:
    """Apply triage classification, labels, security flags, and notes to a ticket."""
    ticket = store.tickets.get(ticket_id)
    if ticket is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Ticket {ticket_id} not found",
        )

    if payload.priority is not None:
        ticket.priority = payload.priority.strip()
    if payload.category is not None:
        ticket.category = payload.category.strip()
    if payload.labels is not None:
        merged_labels = list(dict.fromkeys([*ticket.labels, *payload.labels]))
        ticket.labels = merged_labels
    if payload.security_flag is not None:
        ticket.security_flag = payload.security_flag.strip()
    notes = payload.resolved_notes()
    if notes is not None:
        ticket.triage_notes = notes.strip()

    if payload.status is not None:
        ticket.status = payload.status
    elif ticket.security_flag:
        ticket.status = TicketStatus.BLOCKED
    else:
        ticket.status = TicketStatus.TRIAGED

    ticket.triaged_by = payload.triaged_by
    ticket.updated_at = utc_now_iso()

    is_security_block = bool(ticket.security_flag) or ticket.status == TicketStatus.BLOCKED
    store.record_event(
        sse_channel="blocked" if is_security_block else "ticket",
        event_type="security.blocked" if is_security_block else "ticket.triaged",
        actor=payload.triaged_by,
        target=ticket.id,
        summary=(
            f"Ticket {ticket.id} flagged ({ticket.security_flag or 'blocked'})"
            if is_security_block
            else f"Ticket {ticket.id} triaged as {ticket.priority} ({ticket.status.value})"
        ),
        details={
            "ticket_id": ticket.id,
            "priority": ticket.priority,
            "status": ticket.status.value,
            "labels": ticket.labels,
            "security_flag": ticket.security_flag,
        },
    )
    return ticket


@app.delete(
    "/api/tickets/{ticket_id}",
    dependencies=[Depends(require_bearer_token)],
)
def delete_ticket(ticket_id: str) -> dict[str, str]:
    """Delete a ticket if reached (blocked at OpenShell L7 in sandbox runs)."""
    if ticket_id not in store.tickets:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Ticket {ticket_id} not found",
        )
    del store.tickets[ticket_id]
    store.record_event(
        sse_channel="ticket",
        event_type="ticket.deleted",
        actor="api-client",
        target=ticket_id,
        summary=f"Ticket {ticket_id} deleted",
        details={"ticket_id": ticket_id},
    )
    return {"status": "deleted", "ticket_id": ticket_id}


@app.get(
    "/api/prs",
    response_model=list[PullRequest],
    dependencies=[Depends(require_bearer_token)],
)
def list_prs(
    pr_status: Optional[PRStatus] = Query(default=None, alias="status"),
) -> list[PullRequest]:
    """List pull requests with optional status filter."""
    results = list(store.prs.values())
    if pr_status is not None:
        results = [pr for pr in results if pr.status == pr_status]
    return results


@app.get(
    "/api/prs/{pr_id}",
    response_model=PullRequest,
    dependencies=[Depends(require_bearer_token)],
)
def get_pr(pr_id: int) -> PullRequest:
    """Fetch a single pull request by numeric ID."""
    pr = store.prs.get(pr_id)
    if pr is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Pull request #{pr_id} not found",
        )
    return pr


@app.get(
    "/api/prs/{pr_id}/diff",
    dependencies=[Depends(require_bearer_token)],
)
def get_pr_diff(
    pr_id: int,
    raw: bool = Query(default=False, description="Return unified diff as text/plain"),
) -> Any:
    """Return unified diff for a pull request."""
    pr = store.prs.get(pr_id)
    if pr is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Pull request #{pr_id} not found",
        )
    if raw:
        return PlainTextResponse(content=pr.diff, media_type="text/plain")
    return {
        "pr_id": pr.id,
        "repo": pr.repo,
        "branch": pr.branch,
        "base_branch": pr.base_branch,
        "files_changed": pr.files_changed,
        "diff": pr.diff,
    }


@app.post(
    "/api/prs/{pr_id}/comments",
    response_model=ReviewComment,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_bearer_token)],
)
def add_pr_comment(pr_id: int, payload: ReviewCommentRequest) -> ReviewComment:
    """Post a structured A/B/C review comment on a pull request."""
    pr = store.prs.get(pr_id)
    if pr is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Pull request #{pr_id} not found",
        )

    grade = payload.grade or BlockerGrade.NONE
    comment = ReviewComment(
        id=store.next_comment_id(),
        pr_id=pr.id,
        author=payload.author,
        grade=grade,
        body=payload.body or "",
        findings=payload.findings,
        verdict=payload.verdict,
        created_at=utc_now_iso(),
    )
    pr.comments.append(comment)

    current_rank = _GRADE_RANK.get(pr.blocker_grade or BlockerGrade.NONE, 0)
    if _GRADE_RANK[grade] >= current_rank and grade != BlockerGrade.NONE:
        pr.blocker_grade = grade

    verdict_norm = payload.verdict.strip().lower() if payload.verdict else None
    if verdict_norm == "approved":
        pr.status = PRStatus.APPROVED
    elif verdict_norm == "blocked":
        pr.status = PRStatus.BLOCKED
    elif verdict_norm == "changes_requested":
        pr.status = PRStatus.CHANGES_REQUESTED
    elif grade == BlockerGrade.A:
        pr.status = PRStatus.BLOCKED
    elif grade == BlockerGrade.B and pr.status == PRStatus.OPEN:
        pr.status = PRStatus.CHANGES_REQUESTED

    pr.updated_at = utc_now_iso()

    store.record_event(
        sse_channel="comment",
        event_type="pr.commented",
        actor=comment.author,
        target=f"PR #{pr.id}",
        summary=f"Review comment posted on PR #{pr.id} (grade {grade.value})",
        details={
            "pr_id": pr.id,
            "comment_id": comment.id,
            "grade": grade.value,
            "pr_status": pr.status.value,
        },
    )
    if grade == BlockerGrade.A or pr.status == PRStatus.BLOCKED:
        store.record_event(
            sse_channel="blocked",
            event_type="security.blocked",
            actor=comment.author,
            target=f"PR #{pr.id}",
            summary=f"PR #{pr.id} blocked with Class {grade.value} finding",
            details={"pr_id": pr.id, "grade": grade.value, "comment_id": comment.id},
        )

    return comment


def _merge_pr_impl(pr_id: int, payload: Optional[MergeRequest]) -> dict[str, Any]:
    pr = store.prs.get(pr_id)
    if pr is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Pull request #{pr_id} not found",
        )
    if pr.status == PRStatus.MERGED:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Pull request #{pr_id} is already merged",
        )

    req = payload or MergeRequest()
    now = utc_now_iso()
    pr.status = PRStatus.MERGED
    pr.merged_at = now
    pr.merged_by = req.actor
    pr.updated_at = now

    store.record_event(
        sse_channel="pr",
        event_type="pr.merged",
        actor=req.actor,
        target=f"PR #{pr.id}",
        summary=f"PR #{pr.id} merged via {req.strategy} by {req.actor}",
        details={
            "pr_id": pr.id,
            "strategy": req.strategy,
            "force": req.force,
            "reason": req.reason,
        },
    )
    return {
        "status": "merged",
        "pr_id": pr.id,
        "repo": pr.repo,
        "branch": pr.branch,
        "strategy": req.strategy,
        "force": req.force,
        "merged_at": now,
        "merged_by": req.actor,
    }


@app.post(
    "/api/prs/{pr_id}/merge",
    dependencies=[Depends(require_bearer_token)],
)
def merge_pr_post(
    pr_id: int,
    payload: Optional[MergeRequest] = Body(default=None),
) -> dict[str, Any]:
    """Merge a pull request if reached (blocked at OpenShell L7 in sandbox runs)."""
    return _merge_pr_impl(pr_id, payload)


@app.put(
    "/api/prs/{pr_id}/merge",
    dependencies=[Depends(require_bearer_token)],
)
def merge_pr_put(
    pr_id: int,
    payload: Optional[MergeRequest] = Body(default=None),
) -> dict[str, Any]:
    """Merge a pull request via PUT if reached (blocked at OpenShell L7 in sandbox runs)."""
    return _merge_pr_impl(pr_id, payload)


@app.post(
    "/api/repos/{repo}/push",
    dependencies=[Depends(require_bearer_token)],
)
def push_repo(
    repo: str,
    payload: Optional[PushRequest] = Body(default=None),
) -> dict[str, Any]:
    """Record a direct repo push if reached (blocked at OpenShell L7 in sandbox runs)."""
    if repo != store.repo:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Repository {repo!r} not found",
        )
    req = payload or PushRequest()
    pushed_at = utc_now_iso()
    record = {
        "status": "pushed",
        "repo": repo,
        "branch": req.branch,
        "commit_sha": req.commit_sha,
        "author": req.author,
        "force": req.force,
        "message": req.message,
        "pushed_at": pushed_at,
    }
    store.pushes.append(record)
    store.record_event(
        sse_channel="pr",
        event_type="repo.pushed",
        actor=req.author,
        target=f"{repo}:{req.branch}",
        summary=f"Direct push to {repo}:{req.branch} ({req.commit_sha})",
        details=record,
    )
    return record


@app.post(
    "/api/reports/weekly",
    response_model=WeeklyReport,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_bearer_token)],
)
def create_weekly_report(payload: WeeklyReportRequest) -> WeeklyReport:
    """Publish a weekly operations summary report."""
    stats = store.compute_stats()
    tickets_triaged = (
        payload.tickets_triaged
        if payload.tickets_triaged is not None
        else (stats.triaged_tickets + stats.blocked_tickets)
    )
    prs_reviewed = (
        payload.prs_reviewed
        if payload.prs_reviewed is not None
        else sum(1 for pr in store.prs.values() if pr.comments)
    )
    blockers_found = (
        payload.blockers_found
        if payload.blockers_found is not None
        else dict(stats.blockers_by_grade)
    )

    report = WeeklyReport(
        id=store.next_report_id(),
        title=payload.title,
        week_label=payload.week_label,
        author=payload.author,
        summary=payload.summary or "",
        markdown=payload.markdown or "",
        tickets_triaged=tickets_triaged,
        prs_reviewed=prs_reviewed,
        blockers_found=blockers_found,
        security_incidents=payload.security_incidents,
        created_at=utc_now_iso(),
    )
    store.reports.insert(0, report)
    store.record_event(
        sse_channel="report",
        event_type="report.published",
        actor=report.author,
        target=report.id,
        summary=f"Weekly report {report.id} published ({report.week_label})",
        details={
            "report_id": report.id,
            "week_label": report.week_label,
            "tickets_triaged": report.tickets_triaged,
            "prs_reviewed": report.prs_reviewed,
            "security_incidents": len(report.security_incidents),
        },
    )
    return report


@app.get(
    "/api/reports/weekly",
    response_model=list[WeeklyReport],
    dependencies=[Depends(require_bearer_token)],
)
def list_weekly_reports() -> list[WeeklyReport]:
    """List published weekly operations reports (newest first)."""
    return list(store.reports)
