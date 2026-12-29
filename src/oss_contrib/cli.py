"""Command-line interface for oss-contrib-engine."""

from __future__ import annotations

import shutil
from typing import Annotated

import typer
import uvicorn
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from oss_contrib.agent_backends import (
    BackendUnavailableError,
    detect_available_backends,
    resolve_backend,
)
from oss_contrib.config import EngineSettings
from oss_contrib.dashboard import create_dashboard_app
from oss_contrib.github_client import GitHubAPIError, GitHubClient, find_gh_executable
from oss_contrib.models import DiscoverFilter, RunStatus, SubmissionMode
from oss_contrib.pipeline import ContributionPipeline
from oss_contrib.store import RunStore

app = typer.Typer(
    name="oss-contrib",
    help="Automated policy-aware open-source GitHub contribution engine.",
    no_args_is_help=True,
)
console = Console()


def _make_pipeline() -> tuple[EngineSettings, GitHubClient, ContributionPipeline]:
    settings = EngineSettings()
    github = GitHubClient(token=settings.github_token)
    store = RunStore(settings.db_path)
    return settings, github, ContributionPipeline(github=github, settings=settings, store=store)


@app.command()
def doctor() -> None:
    """Check git, GitHub auth, coding agent backends, and local environment readiness."""
    settings = EngineSettings()
    git_path = shutil.which("git")
    gh_path = find_gh_executable()
    github = GitHubClient(token=settings.github_token)
    backends = detect_available_backends(settings)

    table = Table(title="OSS Contrib Engine Doctor")
    table.add_column("Component", style="bold")
    table.add_column("Status")
    table.add_column("Details")

    table.add_row("git", "OK" if git_path else "MISSING", git_path or "Install git")
    table.add_row("gh CLI", "OK" if gh_path else "MISSING", gh_path or "Optional if GITHUB_TOKEN set")

    gh_user = "Not authenticated"
    if github.has_token:
        try:
            gh_user = f"Authenticated as {github.get_authenticated_user()}"
        except GitHubAPIError as exc:
            gh_user = f"Token present (check failed: {exc})"
    table.add_row("GitHub API", "OK" if github.has_token else "NO TOKEN", gh_user)

    for name, ok in backends.items():
        table.add_row(f"Backend: {name}", "AVAILABLE" if ok else "UNAVAILABLE", "")

    table.add_row("SQLite DB", "READY", str(settings.db_path.resolve()))
    console.print(table)


@app.command()
def discover(
    language: Annotated[list[str] | None, typer.Option("--language", "-l")] = None,
    topic: Annotated[list[str] | None, typer.Option("--topic", "-t")] = None,
    label: Annotated[list[str] | None, typer.Option("--label")] = None,
    repo: Annotated[list[str] | None, typer.Option("--repo", "-r")] = None,
    min_stars: Annotated[int, typer.Option("--min-stars")] = 50,
    max_stars: Annotated[int, typer.Option("--max-stars")] = 25000,
    days: Annotated[int, typer.Option("--days")] = 60,
    limit: Annotated[int, typer.Option("--limit")] = 10,
    check_policy: Annotated[bool, typer.Option("--check-policy/--no-check-policy")] = True,
) -> None:
    """Auto-detect active GitHub repositories and open issues suitable for contribution."""
    _, github, pipe = _make_pipeline()
    if not github.has_token:
        console.print("[yellow]Warning:[/yellow] No GitHub token found; public search rate limits apply.")

    flt = DiscoverFilter(
        languages=language or ["python", "typescript"],
        topics=topic or [],
        labels=label or ["good first issue", "help wanted"],
        min_stars=min_stars,
        max_stars=max_stars,
        pushed_within_days=days,
        limit=limit,
        explicit_repos=repo or [],
    )
    candidates = pipe.discover(flt)

    table = Table(title=f"Discovered Candidates ({len(candidates)})")
    table.add_column("Score", justify="right")
    table.add_column("Repo / Issue")
    table.add_column("Labels")
    table.add_column("AI Policy")
    table.add_column("URL")

    for c in candidates:
        policy_str = "unchecked"
        if check_policy:
            g = pipe.inspect_repo(c.repo.full_name)
            eligible, _ = g.is_eligible_for_automation()
            policy_str = f"{g.ai_policy.value} ({'OK' if eligible else 'BLOCKED'})"
        table.add_row(
            f"{c.score:.1f}",
            f"{c.repo.full_name}#{c.number}\n[dim]{c.title[:60]}[/dim]",
            ", ".join(c.labels[:4]),
            policy_str,
            c.html_url,
        )
    console.print(table)


@app.command()
def inspect(repo: Annotated[str, typer.Argument(help="Repository owner/name")]) -> None:
    """Inspect CONTRIBUTING.md, AGENTS.md, PR template, and AI policy compliance."""
    _, _, pipe = _make_pipeline()
    g = pipe.inspect_repo(repo)
    eligible, reasons = g.is_eligible_for_automation()

    lines = [
        f"[bold]Repository:[/bold] {g.repo_full_name}",
        f"[bold]Eligible for automation:[/bold] {'YES' if eligible else 'NO'}",
        f"[bold]AI Policy:[/bold] {g.ai_policy.value}",
        f"[bold]Governance files found:[/bold] {', '.join(g.found_files) or '(none)'}",
        f"[bold]Conventional commits:[/bold] {g.conventional_commits}",
        f"[bold]DCO Signed-off-by:[/bold] {g.requires_dco_signoff}",
        f"[bold]Requires assignment / discussion:[/bold] {g.requires_issue_assignment} / {g.requires_pre_discussion}",
        f"[bold]Lint commands:[/bold] {', '.join(g.lint_commands) or '(none)'}",
        f"[bold]Test commands:[/bold] {', '.join(g.test_commands) or '(auto-detect)'}",
        f"[bold]Build commands:[/bold] {', '.join(g.build_commands) or '(none)'}",
    ]
    if reasons:
        lines.append(f"[red][bold]Block reasons:[/bold][/red] {'; '.join(reasons)}")
    if g.ai_policy_evidence:
        lines.append("[bold]AI Policy Evidence:[/bold]")
        for ev in g.ai_policy_evidence:
            lines.append(f"  - {ev}")

    console.print(Panel("\n".join(lines), title="Repository Policy Inspection"))


@app.command()
def run(
    repo: Annotated[str | None, typer.Option("--repo", "-r", help="Target owner/repo")] = None,
    issue: Annotated[int | None, typer.Option("--issue", "-i", help="Specific issue number")] = None,
    language: Annotated[list[str] | None, typer.Option("--language", "-l")] = None,
    topic: Annotated[list[str] | None, typer.Option("--topic", "-t")] = None,
    label: Annotated[list[str] | None, typer.Option("--label")] = None,
    limit: Annotated[int, typer.Option("--limit")] = 1,
    mode: Annotated[SubmissionMode, typer.Option("--mode")] = SubmissionMode.REVIEW_GATE,
    backend: Annotated[str, typer.Option("--backend", "-b")] = "auto",
    command_template: Annotated[str | None, typer.Option("--command-template")] = None,
    override_ai_ban: Annotated[bool, typer.Option("--override-ai-ban")] = False,
    ask_merge: Annotated[bool, typer.Option("--ask-merge/--no-ask-merge")] = True,
) -> None:
    """Run the full pipeline: discover -> fork -> check CONTRIBUTING.md -> solve -> verify -> PR."""
    settings, _, pipe = _make_pipeline()
    try:
        agent = resolve_backend(backend, settings=settings, command_template=command_template)
    except BackendUnavailableError as exc:
        console.print(f"[red]Backend error:[/red] {exc}")
        raise typer.Exit(code=2) from exc

    if repo and issue is not None:
        runs = [
            pipe.run_issue(
                repo,
                issue,
                backend=agent,
                mode=mode,
                override_ai_ban=override_ai_ban,
                ask_for_merge=ask_merge,
            )
        ]
    else:
        flt = DiscoverFilter(
            languages=language or ["python", "typescript"],
            topics=topic or [],
            labels=label or ["good first issue", "help wanted"],
            explicit_repos=[repo] if repo else [],
            limit=limit,
        )
        runs = pipe.run_auto(
            flt,
            backend=agent,
            mode=mode,
            override_ai_ban=override_ai_ban,
            ask_for_merge=ask_merge,
        )

    for r in runs:
        console.print(
            Panel(
                f"Run ID: [bold]{r.run_id}[/bold]\n"
                f"Repo: {r.repo_full_name}#{r.issue_number}\n"
                f"Status: [bold]{r.status.value}[/bold]\n"
                f"Branch: {r.branch_name or '-'}\n"
                f"PR URL: {r.pr_url or '-'}\n"
                f"Error: {r.error or '-'}",
                title="Contribution Run Result",
            )
        )


@app.command("list")
def list_runs(
    status: Annotated[RunStatus | None, typer.Option("--status")] = None,
    limit: Annotated[int, typer.Option("--limit")] = 20,
) -> None:
    """List past and staged contribution runs."""
    settings = EngineSettings()
    store = RunStore(settings.db_path)
    runs = store.list_runs(status=status, limit=limit)
    table = Table(title="Contribution Runs")
    table.add_column("Run ID")
    table.add_column("Status")
    table.add_column("Repo / Issue")
    table.add_column("PR")
    table.add_column("Updated")
    for r in runs:
        table.add_row(
            r.run_id,
            r.status.value,
            f"{r.repo_full_name}#{r.issue_number or ''}",
            r.pr_url or "-",
            r.updated_at,
        )
    console.print(table)


@app.command()
def show(run_id: Annotated[str, typer.Argument()]) -> None:
    """Display full explanation report, verification output, and staged PR content for a run."""
    settings = EngineSettings()
    run_obj = RunStore(settings.db_path).get_run(run_id)
    if not run_obj:
        console.print(f"[red]Run not found:[/red] {run_id}")
        raise typer.Exit(code=1)
    if run_obj.summary:
        console.print(Panel(run_obj.summary.explanation_md, title=f"Run {run_id} Explanation"))
    else:
        console.print(run_obj.model_dump_json(indent=2))


@app.command()
def approve(
    run_id: Annotated[str, typer.Argument()],
    draft: Annotated[bool, typer.Option("--draft/--ready")] = False,
    ask_merge: Annotated[bool, typer.Option("--ask-merge/--no-ask-merge")] = True,
) -> None:
    """Push a staged branch to your fork and open the upstream PR."""
    _, _, pipe = _make_pipeline()
    run_obj = pipe.approve_and_submit(run_id, draft=draft, request_merge_comment=ask_merge)
    console.print(f"[green]Opened PR:[/green] {run_obj.pr_url}")


@app.command()
def reject(
    run_id: Annotated[str, typer.Argument()],
    reason: Annotated[str, typer.Option("--reason")] = "Rejected by user",
) -> None:
    """Reject a staged run without pushing."""
    _, _, pipe = _make_pipeline()
    run_obj = pipe.reject_run(run_id, reason=reason)
    console.print(f"[yellow]Run {run_obj.run_id} marked {run_obj.status.value}[/yellow]")


@app.command()
def watch(run_id: Annotated[str, typer.Argument()]) -> None:
    """Check CI status, reviewer comments, and merge state on an opened PR."""
    _, _, pipe = _make_pipeline()
    snap = pipe.watch_run(run_id)
    r = snap["run"]
    console.print(
        f"Run {r.run_id} | PR #{r.pr_number} | status={r.status.value} | "
        f"checks={len(snap['checks'])} | comments={len(snap['comments'])}"
    )


@app.command()
def respond(
    run_id: Annotated[str, typer.Argument()],
    backend: Annotated[str, typer.Option("--backend", "-b")] = "auto",
) -> None:
    """Address reviewer comments or CI failures on an open PR branch."""
    settings, _, pipe = _make_pipeline()
    agent = resolve_backend(backend, settings=settings)
    run_obj = pipe.respond_to_pr(run_id, backend=agent)
    console.print(f"Updated PR {run_obj.pr_url} (status={run_obj.status.value})")


@app.command()
def dashboard(
    host: Annotated[str, typer.Option("--host")] = "127.0.0.1",
    port: Annotated[int, typer.Option("--port")] = 8765,
) -> None:
    """Launch the local FastAPI web dashboard to monitor and approve contributions."""
    settings = EngineSettings()
    web_app = create_dashboard_app(settings=settings)
    uvicorn.run(web_app, host=host, port=port)
