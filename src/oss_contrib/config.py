"""Configuration settings loaded from environment variables and .env."""

from __future__ import annotations

from pathlib import Path

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from oss_contrib.models import SubmissionMode

_ALLOWED_SANDBOX_MODES = {"auto", "local", "docker"}
ALLOWED_AGY_EFFORTS = frozenset({"none", "low", "medium", "high", "xhigh", "max"})


def normalize_agy_effort(val: str) -> str:
    """Validate and normalize Antigravity (`agy`) reasoning effort levels."""
    norm = val.strip().lower()
    if norm not in ALLOWED_AGY_EFFORTS:
        raise ValueError(
            f"Invalid agy effort {val!r}; expected one of {sorted(ALLOWED_AGY_EFFORTS)}"
        )
    return norm


class EngineSettings(BaseSettings):
    """Runtime settings for oss-contrib-engine."""

    model_config = SettingsConfigDict(
        env_prefix="OSS_CONTRIB_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    github_token: SecretStr | None = Field(default=None, validation_alias="GITHUB_TOKEN")
    llm_provider: str = "auto"
    llm_api_key: SecretStr | None = None
    llm_base_url: str | None = None
    llm_model: str | None = None
    agy_model: str | None = None
    agy_triage_model: str | None = None
    agy_triage_effort: str = "low"
    agy_plan_effort: str = "low"
    agy_solve_effort: str = "high"
    reviewer_backend: str = "agy"
    reviewer_model: str | None = None
    reviewer_timeout_sec: int = Field(default=120, ge=30, le=600)
    dashboard_token: SecretStr | None = None

    mode: SubmissionMode = SubmissionMode.DRY_RUN
    workspace_dir: Path = Path("./workspaces")
    artifacts_dir: Path = Path("./artifacts")
    db_path: Path = Path("./.oss-contrib.db")

    max_diff_files: int = Field(default=12, ge=1, le=100)
    max_diff_lines: int = Field(default=600, ge=1, le=10000)
    # Defaults grounded in Baseline A: median solve_verify=294.2s, max=463.1s
    max_fix_attempts: int = Field(default=1, ge=0, le=5)
    max_agent_tool_turns: int = Field(default=10, ge=1, le=50)
    command_timeout_sec: int = Field(default=300, ge=5, le=3600)
    agent_timeout_sec: int = Field(default=360, ge=30, le=3600)
    reproduce_timeout_sec: int = Field(default=180, ge=30, le=1800)
    min_readiness_score: int = Field(default=55, ge=0, le=100)
    sandbox_mode: str = "auto"  # auto | local | docker
    require_container_for_untrusted: bool = True
    enforce_edit_plan: bool = True
    detect_flaky_baseline: bool = True
    max_repo_mb: int = Field(default=250, ge=1, le=5000)
    approve_dco_signoff: bool = False
    require_pr_reply_approval: bool = True
    repo_health_cache_ttl_sec: int = Field(default=21600, ge=0, le=604800)
    claim_stale_days: int = Field(default=14, ge=1, le=365)
    github_retries: int = Field(default=3, ge=0, le=10)
    include_ai_disclosure: bool = True

    max_open_prs_per_repo: int = Field(default=1, ge=1, le=20)
    max_total_open_prs: int = Field(default=1, ge=1, le=100)
    max_prs_per_day: int = Field(default=1, ge=1, le=100)
    max_active_forks: int = Field(default=20, ge=1, le=200)
    max_parallel_workers: int = Field(default=3, ge=1, le=5)
    github_write_cooldown_sec: float = Field(default=4.0, ge=0.0, le=60.0)
    max_job_cost_usd: float = Field(default=1.0, ge=0.0, le=100.0)
    max_daily_cost_usd: float = Field(default=10.0, ge=0.0, le=1000.0)
    max_job_wall_sec: int = Field(default=900, ge=0, le=86400)
    max_calls_per_job: int = Field(default=10, ge=0, le=100)
    min_agy_remaining_fraction: float = Field(default=0.05, ge=0.0, le=1.0)
    check_agy_usage_before_run: bool = True
    retention_days: int = Field(default=90, ge=1, le=3650)
    git_author_name: str = "oss-contrib-bot"
    git_author_email: str = "oss-contrib-bot@users.noreply.github.com"

    @field_validator("sandbox_mode")
    @classmethod
    def _validate_sandbox_mode(cls, val: str) -> str:
        norm = val.strip().lower()
        if norm not in _ALLOWED_SANDBOX_MODES:
            raise ValueError(
                f"Invalid sandbox_mode {val!r}; expected one of {sorted(_ALLOWED_SANDBOX_MODES)}"
            )
        return norm

    @field_validator("agy_triage_effort", "agy_plan_effort", "agy_solve_effort")
    @classmethod
    def _validate_agy_effort(cls, val: str) -> str:
        return normalize_agy_effort(val)

    def get_agy_triage_model(self) -> str | None:
        return self.agy_triage_model or self.agy_model

    def get_reviewer_model(self) -> str:
        """Pick a different model family from the solver when not explicitly configured."""
        if isinstance(self.reviewer_model, str) and self.reviewer_model.strip():
            return self.reviewer_model.strip()
        solver = (self.agy_model or "").lower()
        if "hydrogen" in solver:
            return "gemini-helium-medium"
        return "gemini-4-hydrogen-medium"

    def get_github_token(self) -> str | None:
        return self.github_token.get_secret_value() if self.github_token else None

    def get_llm_api_key(self) -> str | None:
        return self.llm_api_key.get_secret_value() if self.llm_api_key else None

    def get_dashboard_token(self) -> str | None:
        return self.dashboard_token.get_secret_value() if self.dashboard_token else None
