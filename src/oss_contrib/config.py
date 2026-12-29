"""Configuration settings loaded from environment variables and .env."""

from __future__ import annotations

from pathlib import Path

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from oss_contrib.models import SubmissionMode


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
    dashboard_token: SecretStr | None = None

    mode: SubmissionMode = SubmissionMode.REVIEW_GATE
    workspace_dir: Path = Path("./workspaces")
    artifacts_dir: Path = Path("./artifacts")
    db_path: Path = Path("./.oss-contrib.db")

    max_diff_files: int = 12
    max_diff_lines: int = 600
    max_fix_attempts: int = 2
    max_agent_tool_turns: int = 10
    command_timeout_sec: int = 300
    agent_timeout_sec: int = 300
    min_readiness_score: int = 55
    sandbox_mode: str = "auto"  # auto | local | docker
    github_retries: int = 3
    include_ai_disclosure: bool = True

    def get_github_token(self) -> str | None:
        return self.github_token.get_secret_value() if self.github_token else None

    def get_llm_api_key(self) -> str | None:
        return self.llm_api_key.get_secret_value() if self.llm_api_key else None

    def get_dashboard_token(self) -> str | None:
        return self.dashboard_token.get_secret_value() if self.dashboard_token else None
