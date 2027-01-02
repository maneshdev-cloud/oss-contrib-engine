"""Core domain models for oss-contrib-engine."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(UTC).replace(microsecond=0).isoformat()


class SubmissionMode(str, Enum):
    """Controls whether changes stay local, pause for approval, or open a PR."""

    DRY_RUN = "dry-run"
    REVIEW_GATE = "review-gate"
    DRAFT_PR = "draft-pr"
    READY_PR = "ready-pr"


class AIPolicyStatus(str, Enum):
    """Classification of a repository's stance on AI/automated contributions."""

    EXPLICIT_BAN = "explicit_ban"
    RESTRICTED = "restricted"
    DISCLOSURE_REQUIRED = "disclosure_required"
    EXPLICITLY_ALLOWED = "explicitly_allowed"
    SILENT = "silent"
    AMBIGUOUS = "ambiguous"


class DecisionVerdict(str, Enum):
    """Pre-fork human-like contribution judgment verdict."""

    PROCEED = "proceed"
    NEEDS_CLARIFICATION = "needs_clarification"
    SKIP = "skip"


class ImpactLevel(str, Enum):
    """Estimated engineering value of resolving a candidate issue."""

    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"
    TRIVIAL_NOISE = "trivial_noise"


class RunStatus(str, Enum):
    """Lifecycle status of an automated contribution run."""

    PENDING = "pending"
    RUNNING = "running"
    DISCOVERED = "discovered"
    SKIPPED_TRIAGE = "skipped_triage"
    BLOCKED_POLICY = "blocked_policy"
    FORKED = "forked"
    SOLVED = "solved"
    FAILED_VERIFICATION = "failed_verification"
    NEEDS_ENV_FIX = "needs_env_fix"
    NO_CONFIDENT_FIX = "no_confident_fix"
    NEEDS_MAINTAINER = "needs_maintainer"
    WAITING = "waiting"
    PAUSED_CREDITS = "paused_credits"
    AWAITING_APPROVAL = "awaiting_approval"
    PR_OPENED = "pr_opened"
    MERGED = "merged"
    CLOSED = "closed"
    REJECTED = "rejected"
    ERROR = "error"


class DiscoverFilter(BaseModel):
    """Filter criteria for auto-detecting candidate repositories and issues."""

    languages: list[str] = Field(default_factory=lambda: ["python", "typescript"])
    topics: list[str] = Field(default_factory=list)
    labels: list[str] = Field(default_factory=lambda: ["good first issue", "help wanted"])
    min_stars: int = Field(default=50, ge=0)
    max_stars: int | None = Field(default=25000, ge=1)
    pushed_within_days: int = Field(default=60, ge=1)
    limit: int = Field(default=10, ge=1, le=50)
    strict_welcoming: bool = True
    max_open_prs: int = Field(default=300, ge=1)
    exclude_repos: list[str] = Field(default_factory=list)
    explicit_repos: list[str] = Field(default_factory=list)
    explicit_issues: list[int] = Field(default_factory=list)
    search_query: str = ""
    include_existing_forks: bool = True
    require_license: bool = True
    avoid_beginner_issues: bool = False


class RepoSummary(BaseModel):
    """Metadata for a candidate upstream GitHub repository."""

    full_name: str
    owner: str
    name: str
    description: str = ""
    default_branch: str = "main"
    stars: int = 0
    size_kb: int = 0
    language: str = ""
    topics: list[str] = Field(default_factory=list)
    license_spdx: str | None = None
    archived: bool = False
    disabled: bool = False
    is_mirror: bool = False
    is_template: bool = False
    pulls_enabled: bool = True
    pr_collaboration_restricted: bool = False
    has_issues: bool = True
    pushed_at: str = ""
    html_url: str = ""
    clone_url: str = ""


class RepoHealthMetrics(BaseModel):
    """Empirical maintainer responsiveness & external contribution acceptance signals."""

    recent_merged_prs: int = 0
    external_merged_prs: int = 0
    external_merge_ratio: float = 0.0
    open_prs_count: int = 0
    closed_unmerged_prs: int = 0
    days_since_last_merge: int | None = None
    has_cla_gate: bool = False
    receptivity_score: int = 50
    small_sample_warning: bool = False
    median_first_response_hours: float | None = None
    median_merge_hours: float | None = None
    active_reviewers_count: int = 0
    scorecard_score: float | None = None
    fetched_at: str = Field(default_factory=utc_now_iso)
    ttl_sec: int = 21600
    signals: list[str] = Field(default_factory=list)


class DecisionBrief(BaseModel):
    """Pre-fork senior engineering verdict weighing pros, cons, reproducibility, and impact."""

    verdict: DecisionVerdict
    impact_level: ImpactLevel = ImpactLevel.MEDIUM
    confidence: int = 75
    reproducible_on_host: bool = True
    already_claimed: bool = False
    is_security_sensitive: bool = False
    host_os: str = ""
    repo_health: RepoHealthMetrics | None = None
    pros: list[str] = Field(default_factory=list)
    cons: list[str] = Field(default_factory=list)
    risks: list[str] = Field(default_factory=list)
    rationale: str = ""
    evaluation_source: str = "deterministic_triage"
    claim_status: str = ""
    claim_who: str = ""
    claim_when: str = ""
    claim_evidence_quote: str = ""
    draft_clarifying_question: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    thinking_tokens: int = 0
    cost_usd: float = 0.0
    cost_is_estimated: bool = False
    wall_seconds: float = 0.0


class IssueCandidate(BaseModel):
    """Candidate GitHub issue scored for automated contribution suitability."""

    repo: RepoSummary
    number: int
    title: str
    body: str = ""
    labels: list[str] = Field(default_factory=list)
    state: str = "open"
    assignees: list[str] = Field(default_factory=list)
    comments_count: int = 0
    created_at: str = ""
    updated_at: str = ""
    html_url: str = ""
    has_linked_pr: bool = False
    locked: bool = False
    is_pull_request: bool = False
    score: float = 0.0
    score_reasons: list[str] = Field(default_factory=list)
    score_breakdown: dict[str, float] = Field(default_factory=dict)
    beginner_reserved: bool = False
    already_forked: bool = False
    fork_full_name: str | None = None
    repo_health: RepoHealthMetrics | None = None


class RepoGuidelines(BaseModel):
    """Extracted governance, AI policy, workflow commands, and PR template."""

    repo_full_name: str
    ai_policy: AIPolicyStatus = AIPolicyStatus.SILENT
    ai_policy_evidence: list[str] = Field(default_factory=list)
    ai_policy_source_file: str = ""
    ai_policy_confidence: int = 100
    ai_policy_conditions: list[str] = Field(default_factory=list)
    ai_policy_rules: list[dict[str, Any]] = Field(default_factory=list)
    ai_policy_reason: str = ""
    governance_hash: str = ""
    needs_human_review: bool = False
    requires_issue_assignment: bool = False
    requires_pre_discussion: bool = False
    requires_dco_signoff: bool = False
    conventional_commits: bool = False
    branch_prefix: str | None = None
    preferred_base_branch: str | None = None
    forbidden_paths: list[str] = Field(default_factory=list)
    test_commands: list[str] = Field(default_factory=list)
    lint_commands: list[str] = Field(default_factory=list)
    build_commands: list[str] = Field(default_factory=list)
    ci_commands: list[str] = Field(default_factory=list)
    pr_template: str | None = None
    security_policy_present: bool = False
    org_defaults_loaded: bool = False
    found_files: list[str] = Field(default_factory=list)
    raw_excerpts: dict[str, str] = Field(default_factory=dict)

    def is_eligible_for_automation(self) -> tuple[bool, list[str]]:
        """Return whether automated contribution is permitted under parsed guidelines."""
        reasons: list[str] = []
        if self.ai_policy == AIPolicyStatus.EXPLICIT_BAN:
            reasons.append("Repository explicitly restricts AI/automated pull requests.")
        elif self.ai_policy == AIPolicyStatus.AMBIGUOUS:
            if self.ai_policy_reason == "classifier_unavailable":
                reasons.append("Repository AI contribution policy is ambiguous (classifier_unavailable); needs human review.")
            else:
                reasons.append("Repository AI contribution policy is ambiguous; needs human review.")
        if self.requires_issue_assignment:
            reasons.append("Repository requires prior issue assignment before opening a PR.")
        if self.requires_pre_discussion:
            reasons.append("Repository requires maintainer discussion/approval before a PR.")
        return (len(reasons) == 0, reasons)


class DiffCheckResult(BaseModel):
    """Result of diff safety and scope validation."""

    passed: bool
    files_changed: list[str] = Field(default_factory=list)
    insertions: int = 0
    deletions: int = 0
    violations: list[str] = Field(default_factory=list)
    requires_human_approval: bool = False
    high_risk_files: list[str] = Field(default_factory=list)


class VerificationCheck(BaseModel):
    """Outcome of executing a single local verification command."""

    command: str
    kind: str
    exit_code: int
    duration_sec: float
    passed: bool
    status: str = ""
    advisory: bool = False
    output_tail: str = ""


class VerificationReport(BaseModel):
    """Aggregated outcome of all local lint/test/build verification commands."""

    passed: bool
    checks: list[VerificationCheck] = Field(default_factory=list)
    detected_stack: str = "unknown"
    flaky_commands: list[str] = Field(default_factory=list)
    env_error: bool = False
    reproduction_verified: bool | None = None
    reproduction_note: str = ""
    reproduction_signature: str = ""
    reproduction_classification: str = ""
    no_repro_reason: str = ""


class EditPlan(BaseModel):
    """Explicit written plan produced before editing code (`H03`/`H04`)."""

    root_cause: str
    planned_files: list[str] = Field(default_factory=list)
    test_approach: str = ""
    source: str = "heuristic"
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    thinking_tokens: int = 0
    cost_usd: float = 0.0
    cost_is_estimated: bool = False
    wall_seconds: float = 0.0


class EnvironmentCompatibility(BaseModel):
    """Checks for submodules, Git LFS, repo size, external services, GPU, and OS (`F05`/`F06`)."""

    compatible: bool = True
    issues: list[str] = Field(default_factory=list)
    has_submodules: bool = False
    has_lfs: bool = False
    requires_gpu: bool = False
    requires_external_services: list[str] = Field(default_factory=list)
    unsupported_os: str | None = None


class QualityCheckItem(BaseModel):
    """Individual score component from the pre-PR quality gate."""

    name: str
    points: int
    max_points: int
    passed: bool
    detail: str = ""


class QualityReport(BaseModel):
    """Pre-PR readiness evaluation score and diagnostics."""

    score: int
    max_score: int = 100
    passed: bool
    checks: list[QualityCheckItem] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class TelemetryStats(BaseModel):
    """Measured runtime, token/cost usage, and provenance telemetry (`H09`/`L04`)."""

    stage_durations_sec: dict[str, float] = Field(default_factory=dict)
    total_duration_sec: float = 0.0
    solve_attempts: int = 0
    sandbox_kind: str = "local-scrubbed"
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    thinking_tokens: int = 0
    total_tokens: int = 0
    llm_calls: int = 0
    estimated_cost_usd: float = 0.0
    cost_is_estimated: bool = True
    budget_stop_reason: str = ""
    model_name: str = ""
    prompt_version: str = "v2"
    prompt_hash: str = ""
    tool_versions: dict[str, str] = Field(default_factory=dict)
    denied_actions: list[dict[str, Any]] = Field(default_factory=list)
    reproduction_reasons: dict[str, int] = Field(default_factory=dict)
    unsafe_permissions: bool = False


class ContributionSummary(BaseModel):
    """Human-readable explanation and PR metadata grounded in diff & tests."""

    pr_title: str
    pr_body: str
    commit_message: str
    explanation_md: str
    files_summary: list[str] = Field(default_factory=list)


class ActionMilestone(BaseModel):
    """Structured non-log milestone entry showing exact steps taken on a repository."""

    ts: str = Field(default_factory=utc_now_iso)
    stage: str
    title: str
    detail: str = ""
    outcome: str = "done"


class ContributionRun(BaseModel):
    """Persistent state for one end-to-end contribution pipeline run."""

    run_id: str
    status: RunStatus = RunStatus.PENDING
    mode: SubmissionMode = SubmissionMode.REVIEW_GATE
    backend: str = "auto"
    repo_full_name: str
    issue_number: int | None = None
    issue_title: str = ""
    issue_url: str = ""
    fork_full_name: str | None = None
    branch_name: str | None = None
    workspace_path: str | None = None
    staged_commit_sha: str | None = None
    staged_summary_hash: str | None = None
    checkpoint_stage: str = ""
    pending_summary: str = ""
    priority_reason: str = ""
    action_steps: list[ActionMilestone] = Field(default_factory=list)
    guidelines: RepoGuidelines | None = None
    decision: DecisionBrief | None = None
    edit_plan: EditPlan | None = None
    repo_map_excerpt: str = ""
    diff_check: DiffCheckResult | None = None
    diff_patch: str = ""
    baseline_verification: VerificationReport | None = None
    verification: VerificationReport | None = None
    quality: QualityReport | None = None
    review_verdict: str | None = None
    review_notes: list[str] = Field(default_factory=list)
    telemetry: TelemetryStats = Field(default_factory=TelemetryStats)
    summary: ContributionSummary | None = None
    pr_url: str | None = None
    pr_number: int | None = None
    pr_state: str | None = None
    pr_feedback: dict[str, Any] = Field(default_factory=dict)
    processed_comment_ids: list[str] = Field(default_factory=list)
    pending_pr_reply: str | None = None
    draft_clarifying_question: str = ""
    follow_up_count: int = 0
    error: str | None = None
    failure_category: str = ""
    events: list[dict[str, Any]] = Field(default_factory=list)
    created_at: str = Field(default_factory=utc_now_iso)
    updated_at: str = Field(default_factory=utc_now_iso)
