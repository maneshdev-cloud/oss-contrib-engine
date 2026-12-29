"""Configuration settings loaded from environment variables and .env."""

from __future__ import annotations

from pathlib import Path

from pydantic import Field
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

    github_token: str | None = Field(default=None, validation_alias="GITHUB_TOKEN")
    llm_provider: str = "auto"
    llm_api_key: str | None = None
    llm_base_url: str | None = None
    llm_model: str | None = None

    mode: SubmissionMode = SubmissionMode.REVIEW_GATE
    workspace_dir: Path = Path("./workspaces")
    artifacts_dir: Path = Path("./artifacts")
    db_path: Path = Path("./.oss-contrib.db")

    max_diff_files: int = 12
    max_diff_lines: int = 600
    max_fix_attempts: int = 2
    command_timeout_sec: int = 300
    agent_timeout_sec: int = 300
    include_ai_disclosure: bool = True
