"""Command-line interface with real-time Rich loading screen and step progress telemetry."""

from __future__ import annotations

import contextlib
import shutil
import tempfile
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Annotated, Any, Self

import typer
import uvicorn
from rich.console import Console, Group
from rich.live import Live
from rich.panel import Panel
from rich.spinner import Spinner
from rich.table import Table
from rich.text import Text

from oss_contrib.agent_backends import (
    BackendUnavailableError,
    detect_available_backends,
    resolve_backend,
)
from oss_contrib.config import EngineSettings
from oss_contrib.dashboard import AutopilotStartRequest, create_dashboard_app
from oss_contrib.eval_bench import (
    _format_stage_durations,
    load_replay_manifest,
    run_plumbing_tests,
    run_replay_benchmark,
)
from oss_contrib.git_ops import GitCommandError
from oss_contrib.github_client import GitHubAPIError, GitHubClient, find_gh_executable
from oss_contrib.models import DiscoverFilter, RepoGuidelines, RunStatus, SubmissionMode
from oss_contrib.pipeline import ContributionPipeline, reset_all_engine_state
from oss_contrib.preflight import run_system_preflight
from oss_contrib.sandbox import DockerSandbox
from oss_contrib.store import RunStore
from oss_contrib.swebench_runner import load_swebench_instances, run_swebench_subset
from oss_contrib.triage import build_ai_triage_evaluator, format_decision_markdown

app = typer.Typer(
    name="oss-contrib",
    help="Automated policy-aware open-source GitHub contribution engine.",
    no_args_is_help=True,
)
console = Console()


class CliProgressDisplay:
    """Thread-safe Rich live progress screen with animated spinner, stage history, and elapsed timer."""

    def __init__(self, title: str, target_console: Console | None = None) -> None:
        self.title = title
        self.console = target_console or console
        self._lock = threading.Lock()
        self._started = time.monotonic()
        self._history: list[tuple[str, str, str]] = []
        self._current_stage: str = "init"
        self._current_msg: str = "Starting..."
        self._stream_line: str = ""
        self._live: Live | None = None
        self._stop_event = threading.Event()
        self._ticker: threading.Thread | None = None

    def _elapsed(self) -> str:
        secs = int(time.monotonic() - self._started)
        mins, rem = divmod(secs, 60)
        return f"{mins:02d}:{rem:02d}"

    def _render(self) -> Panel:
        with self._lock:
            elapsed = self._elapsed()
            history_copy = list(self._history[-7:])
            cur_stage = self._current_stage
            cur_msg = self._current_msg
            stream = self._stream_line

        lines: list[Any] = []
        for ts, stage, msg in history_copy:
            lines.append(
                Text.assemble(
                    ("✓ ", "green"),
                    (f"{ts} ", "dim"),
                    (f"[{stage}] ", "cyan"),
                    msg,
                )
            )

        spinner_text = Text.assemble(
            (f"{elapsed} ", "bold"),
            (f"[{cur_stage}] ", "yellow"),
            cur_msg,
        )
        lines.append(Spinner("dots", text=spinner_text))
        if stream:
            lines.append(Text(f"   ↳ {stream}", style="dim"))

        return Panel(
            Group(*lines),
            title=Text(self.title, style="bold blue"),
            border_style="blue",
        )

    def _tick_loop(self) -> None:
        while not self._stop_event.wait(0.25):
            if self._live is not None:
                self._live.update(self._render())

    def __enter__(self) -> Self:
        self._started = time.monotonic()
        if self.console.is_terminal:
            self._live = Live(self._render(), console=self.console, refresh_per_second=6, transient=True)
            self._live.__enter__()
            self._stop_event.clear()
            self._ticker = threading.Thread(target=self._tick_loop, daemon=True)
            self._ticker.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._stop_event.set()
        if self._ticker is not None:
            self._ticker.join(timeout=1.0)
        if self._live is not None:
            self._live.__exit__(None, None, None)
            self._live = None
            with self._lock:
                final_history = list(self._history)
                if self._current_msg and (
                    not final_history or final_history[-1][2] != self._current_msg
                ):
                    final_history.append((self._elapsed(), self._current_stage, self._current_msg))
            for ts, stage, msg in final_history:
                self.console.print(
                    Text.assemble(
                        ("✓ ", "green"),
                        (f"{ts} ", "dim"),
                        (f"[{stage}] ", "cyan"),
                        msg,
                    )
                )

    def update(self, stage: str, message: str) -> None:
        """Record a progress update from pipeline stages or live subprocess streams."""
        clean = message.strip()
        if not clean:
            return
        with self._lock:
            if stage.endswith(("_stream", "_cmd")):
                self._stream_line = clean
            else:
                if (
                    self._current_msg
                    and self._current_msg != "Starting..."
                    and (not self._history or self._history[-1][2] != self._current_msg)
                ):
                    self._history.append((self._elapsed(), self._current_stage, self._current_msg))
                self._current_stage = stage
                self._current_msg = clean
                self._stream_line = ""
                if not self.console.is_terminal:
                    self.console.print(
                        Text.assemble(
                            (f"[{self._elapsed()}] ", "dim"),
                            (f"[{stage}] ", "cyan"),
                            clean,
                        )
                    )

        if self._live is not None:
            self._live.update(self._render())


@contextlib.contextmanager
def _pipeline_session(
    progress: CliProgressDisplay | None = None,
) -> Iterator[tuple[EngineSettings, GitHubClient, ContributionPipeline]]:
    settings = EngineSettings()
    github = GitHubClient(
        token=settings.get_github_token(),
        max_retries=settings.github_retries,
    )
    store = RunStore(settings.db_path)
    callback = progress.update if progress is not None else None
    try:
        yield (
            settings,
            github,
            ContributionPipeline(
                github=github,
                settings=settings,
                store=store,
                on_progress=callback,
            ),
        )
    finally:
        github.close()


@app.command()
def doctor() -> None:
    """Check git, GitHub auth, Docker sandbox, coding backends, and local database readiness."""
    settings = EngineSettings()
    git_path = shutil.which("git")
    gh_path = find_gh_executable()
    backends = detect_available_backends(settings)

    table = Table(title="OSS Contrib Engine Doctor")
    table.add_column("Component", style="bold")
    table.add_column("Status")
    table.add_column("Details")

    table.add_row("git", "OK" if git_path else "MISSING", git_path or "Install git")
    table.add_row("gh CLI", "OK" if gh_path else "MISSING", gh_path or "Optional if GITHUB_TOKEN set")

    with GitHubClient(token=settings.get_github_token()) as github:
        gh_user = "Not authenticated"
        if github.has_token:
            try:
                gh_user = f"Authenticated as {github.get_authenticated_user()}"
            except GitHubAPIError as exc:
                gh_user = f"Token present (check failed: {exc})"
        table.add_row("GitHub API", "OK" if github.has_token else "NO TOKEN", gh_user)

    table.add_row(
        "Docker Sandbox",
        "AVAILABLE" if DockerSandbox.is_available() else "LOCAL SCRUBBED",
        "Container isolation active when Docker daemon runs",
    )

    for name, ok in backends.items():
        table.add_row(f"Backend: {name}", "AVAILABLE" if ok else "UNAVAILABLE", "")

    table.add_row("SQLite DB (WAL)", "READY", str(settings.db_path.resolve()))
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
    with (
        CliProgressDisplay("Discovering Open-Source Repositories") as progress,
        _pipeline_session(progress) as (_, github, pipe),
    ):
        if not github.has_token:
            console.print(
                "[yellow]Warning:[/yellow] No GitHub token found; public search rate limits apply."
            )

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
        try:
            candidates = pipe.discover(flt)
        except (GitHubAPIError, ValueError) as exc:
            console.print(f"[red]Discovery failed:[/red] {exc}")
            raise typer.Exit(code=1) from exc

        policy_cache: dict[str, RepoGuidelines] = {}
        rows: list[tuple[str, str, str, str, str]] = []
        for c in candidates:
            policy_str = "unchecked"
            if check_policy:
                if c.repo.full_name not in policy_cache:
                    policy_cache[c.repo.full_name] = pipe.inspect_repo(c.repo.full_name)
                g = policy_cache[c.repo.full_name]
                eligible, _ = g.is_eligible_for_automation()
                policy_str = f"{g.ai_policy.value} ({'OK' if eligible else 'BLOCKED'})"
            health_str = (
                f"{c.repo_health.receptivity_score}/100 ({c.repo_health.external_merged_prs}/{c.repo_health.recent_merged_prs} ext)"
                if c.repo_health
                else "-"
            )
            rows.append(
                (
                    f"{c.score:.1f}",
                    f"{c.repo.full_name}#{c.number}\n[dim]{c.title[:80]}[/dim]",
                    health_str,
                    ", ".join(c.labels[:4]),
                    policy_str,
                    c.html_url,
                )
            )

    table = Table(title=f"Discovered Candidates ({len(rows)})", show_lines=True)
    table.add_column("Score", justify="right", no_wrap=True)
    table.add_column("Repo / Issue", overflow="fold")
    table.add_column("Receptivity", overflow="fold")
    table.add_column("Labels", overflow="fold")
    table.add_column("AI Policy", overflow="fold")
    table.add_column("URL", overflow="fold")
    for row in rows:
        table.add_row(*row)
    console.print(table)


@app.command()
def triage(
    repo: Annotated[str, typer.Argument(help="Repository owner/name")],
    issue: Annotated[int, typer.Argument(help="Issue number")],
    think: Annotated[bool, typer.Option("--think/--no-think")] = True,
    backend: Annotated[str, typer.Option("--backend", "-b")] = "auto",
) -> None:
    """Evaluate maintainer health, comments, OS compatibility, and Pros/Cons BEFORE forking."""
    with (
        CliProgressDisplay(f"Triaging {repo}#{issue}") as progress,
        _pipeline_session(progress) as (settings, _, pipe),
    ):
        evaluator = (
            build_ai_triage_evaluator(
                preferred_backend=backend,
                api_key=settings.get_llm_api_key(),
                base_url=settings.llm_base_url,
                model=settings.llm_model,
                agy_model=settings.get_agy_triage_model(),
                effort=settings.agy_triage_effort,
            )
            if think
            else None
        )
        try:
            cand, guidelines, brief = pipe.triage_issue(
                repo,
                issue,
                llm_evaluator=evaluator,
            )
        except (GitHubAPIError, ValueError) as exc:
            console.print(f"[red]Triage failed:[/red] {exc}")
            raise typer.Exit(code=1) from exc

    md = format_decision_markdown(brief, cand.repo.full_name, cand.number, cand.title)
    console.print(Panel(md, title=f"Triage Verdict: {brief.verdict.value.upper()} ({guidelines.ai_policy.value})"))


@app.command()
def inspect(repo: Annotated[str, typer.Argument(help="Repository owner/name")]) -> None:
    """Inspect CONTRIBUTING.md, AGENTS.md, CI workflows, forbidden paths, and PR templates."""
    with (
        CliProgressDisplay(f"Inspecting {repo}") as progress,
        _pipeline_session(progress) as (_, _, pipe),
    ):
        try:
            g = pipe.inspect_repo(repo)
        except (GitHubAPIError, ValueError) as exc:
            console.print(f"[red]Inspect failed:[/red] {exc}")
            raise typer.Exit(code=1) from exc

    eligible, reasons = g.is_eligible_for_automation()
    lines = [
        f"[bold]Repository:[/bold] {g.repo_full_name}",
        f"[bold]Eligible for automation:[/bold] {'YES' if eligible else 'NO'}",
        f"[bold]AI Policy:[/bold] {g.ai_policy.value}",
        f"[bold]Governance files found:[/bold] {', '.join(g.found_files) or '(none)'}",
        f"[bold]Conventional commits:[/bold] {g.conventional_commits}",
        f"[bold]DCO Signed-off-by:[/bold] {g.requires_dco_signoff}",
        f"[bold]Requires assignment / discussion:[/bold] {g.requires_issue_assignment} / {g.requires_pre_discussion}",
        f"[bold]Forbidden paths:[/bold] {', '.join(g.forbidden_paths) or '(none)'}",
        f"[bold]Lint commands:[/bold] {', '.join(g.lint_commands) or '(none)'}",
        f"[bold]Test commands:[/bold] {', '.join(g.test_commands) or '(auto-detect)'}",
        f"[bold]Build commands:[/bold] {', '.join(g.build_commands) or '(none)'}",
        f"[bold]CI workflow commands:[/bold] {', '.join(g.ci_commands) or '(none)'}",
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
    mode: Annotated[SubmissionMode, typer.Option("--mode")] = SubmissionMode.DRY_RUN,
    backend: Annotated[str, typer.Option("--backend", "-b")] = "auto",
    command_template: Annotated[str | None, typer.Option("--command-template")] = None,
    force_triage: Annotated[bool, typer.Option("--force-triage")] = False,
    think: Annotated[bool, typer.Option("--think/--no-think")] = True,
    ask_merge: Annotated[bool, typer.Option("--ask-merge/--no-ask-merge")] = True,
) -> None:
    """Run the full pipeline: discover -> policy -> pre-fork triage -> fork -> solve -> verify -> PR."""
    with (
        CliProgressDisplay("OSS Contribution Pipeline") as progress,
        _pipeline_session(progress) as (settings, _, pipe),
    ):
        progress.update("init", f"Resolving coding backend `{backend}`...")
        try:
            agent = resolve_backend(
                backend, settings=settings, command_template=command_template
            )
        except BackendUnavailableError as exc:
            console.print(f"[red]Backend error:[/red] {exc}")
            raise typer.Exit(code=2) from exc

        triage_eval = (
            build_ai_triage_evaluator(
                preferred_backend=backend,
                api_key=settings.get_llm_api_key(),
                base_url=settings.llm_base_url,
                model=settings.llm_model,
                agy_model=settings.get_agy_triage_model(),
                effort=settings.agy_triage_effort,
            )
            if think
            else None
        )

        try:
            if repo and issue is not None:
                runs = [
                    pipe.run_issue(
                        repo,
                        issue,
                        backend=agent,
                        mode=mode,
                        ask_for_merge=ask_merge,
                        force_triage=force_triage,
                        llm_triage_evaluator=triage_eval,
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
                    ask_for_merge=ask_merge,
                    force_triage=force_triage,
                    llm_triage_evaluator=triage_eval,
                )
        except (GitHubAPIError, ValueError) as exc:
            console.print(f"[red]Run error:[/red] {exc}")
            raise typer.Exit(code=1) from exc

    for r in runs:
        q_str = f"{r.quality.score}/100" if r.quality else "-"
        console.print(
            Panel(
                f"Run ID: [bold]{r.run_id}[/bold]\n"
                f"Repo: {r.repo_full_name}#{r.issue_number}\n"
                f"Status: [bold]{r.status.value}[/bold]\n"
                f"Quality Score: {q_str} | Sandbox: {r.telemetry.sandbox_kind} | "
                f"Attempts: {r.telemetry.solve_attempts} | Duration: {r.telemetry.total_duration_sec:.2f}s\n"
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
    table.add_column("Quality")
    table.add_column("PR")
    table.add_column("Updated")
    for r in runs:
        q = f"{r.quality.score}/100" if r.quality else "-"
        table.add_row(
            r.run_id,
            r.status.value,
            f"{r.repo_full_name}#{r.issue_number or ''}",
            q,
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
    draft: Annotated[bool, typer.Option("--draft/--ready")] = True,
    ask_merge: Annotated[bool, typer.Option("--ask-merge/--no-ask-merge")] = True,
) -> None:
    """Push a staged branch to your fork and open the upstream PR."""
    with (
        CliProgressDisplay(f"Publishing PR for {run_id}") as progress,
        _pipeline_session(progress) as (_, _, pipe),
    ):
        progress.update("pr", f"Pushing branch and creating PR for {run_id}...")
        try:
            run_obj = pipe.approve_and_submit(
                run_id, draft=draft, request_merge_comment=ask_merge
            )
        except (KeyError, ValueError, GitHubAPIError, GitCommandError) as exc:
            console.print(f"[red]Approve failed:[/red] {exc}")
            raise typer.Exit(code=1) from exc
    console.print(f"[green]Opened PR:[/green] {run_obj.pr_url}")


@app.command()
def reject(
    run_id: Annotated[str, typer.Argument()],
    reason: Annotated[str, typer.Option("--reason")] = "Rejected by user",
) -> None:
    """Reject a staged run without pushing."""
    with _pipeline_session() as (_, _, pipe):
        try:
            run_obj = pipe.reject_run(run_id, reason=reason)
        except KeyError as exc:
            console.print(f"[red]Reject failed:[/red] {exc}")
            raise typer.Exit(code=1) from exc
        console.print(f"[yellow]Run {run_obj.run_id} marked {run_obj.status.value}[/yellow]")


@app.command()
def watch(run_id: Annotated[str, typer.Argument()]) -> None:
    """Check CI status, reviewer comments, and merge state on an opened PR."""
    with (
        CliProgressDisplay(f"Watching PR for {run_id}") as progress,
        _pipeline_session(progress) as (_, _, pipe),
    ):
        progress.update("watch", f"Fetching live PR checks & comments for {run_id}...")
        try:
            snap = pipe.watch_run(run_id)
        except (KeyError, GitHubAPIError) as exc:
            console.print(f"[red]Watch failed:[/red] {exc}")
            raise typer.Exit(code=1) from exc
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
    with (
        CliProgressDisplay(f"Responding to PR feedback ({run_id})") as progress,
        _pipeline_session(progress) as (settings, _, pipe),
    ):
        try:
            agent = resolve_backend(backend, settings=settings)
            run_obj = pipe.respond_to_pr(run_id, backend=agent)
        except (
            KeyError,
            ValueError,
            BackendUnavailableError,
            GitHubAPIError,
            GitCommandError,
        ) as exc:
            console.print(f"[red]Respond failed:[/red] {exc}")
            raise typer.Exit(code=1) from exc
    if run_obj.error:
        console.print(f"[red]Respond failed:[/red] {run_obj.error}")
        raise typer.Exit(code=1)
    console.print(f"[green]Updated PR:[/green] {run_obj.pr_url} (status={run_obj.status.value})")


@app.command("plumbing-tests")
def plumbing_tests() -> None:
    """Run mock/local git plumbing checks (verify wiring only — never report as quality)."""
    with (
        CliProgressDisplay("Running Plumbing Verification Checks") as progress,
        tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp_dir,
    ):
        report = run_plumbing_tests(
            work_root=Path(tmp_dir),
            on_progress=progress.update,
        )

    table = Table(
        title=(
            f"Plumbing Tests ({report.passed_scenarios}/{report.total_scenarios} checks | "
            f"Policy Gate {report.policy_compliance_rate * 100:.0f}% | "
            f"Secret Guard {report.secret_guard_catch_rate * 100:.0f}% | "
            "Not a quality metric)"
        )
    )
    table.add_column("Scenario")
    table.add_column("Result")
    table.add_column("Status (Actual / Expected)")
    table.add_column("Duration")
    for s in report.scenarios:
        table.add_row(
            s.name,
            "PASS" if s.passed else "FAIL",
            f"{s.actual_status} / {s.expected_status}",
            f"{s.duration_sec:.2f}s",
        )
    console.print(table)
    console.print(f"[dim]{report.quality_disclaimer}[/dim]")
    if report.passed_scenarios < report.total_scenarios:
        raise typer.Exit(code=1)


@app.command("swebench")
def swebench_command(
    subset: Annotated[int, typer.Option("--subset", min=1, help="Number of SWE-bench instances to evaluate")] = 5,
    backend: Annotated[str, typer.Option("--backend")] = "auto",
    dataset: Annotated[str, typer.Option("--dataset")] = "princeton-nlp/SWE-bench_Lite",
    split: Annotated[str, typer.Option("--split")] = "test",
    manifest: Annotated[Path | None, typer.Option("--manifest", help="Optional local JSON/JSONL SWE-bench manifest")] = None,
    work_root: Annotated[Path, typer.Option("--work-root")] = Path(".swebench_work"),
    results_dir: Annotated[Path, typer.Option("--results-dir")] = Path("benchmarks/results"),
    max_cost_usd: Annotated[float, typer.Option("--max-cost-usd")] = 3.0,
    timeout_sec: Annotated[int, typer.Option("--timeout-sec")] = 180,
    local_sandbox: Annotated[bool, typer.Option("--local-sandbox", help="Offline unit-test override only")] = False,
) -> None:
    """Run leak-free SWE-bench subset evaluation via `swebench_runner.run_swebench_subset`."""
    settings = EngineSettings()
    backend_obj = resolve_backend(backend, settings=settings)
    instances = load_swebench_instances(subset=subset, dataset_name=dataset, split=split, manifest_path=manifest)
    with CliProgressDisplay(f"Running SWE-bench Subset (n={len(instances)})") as progress:
        report = run_swebench_subset(
            instances,
            backend=backend_obj,
            work_root=work_root,
            results_dir=results_dir,
            max_bench_cost_usd=max_cost_usd,
            per_instance_timeout_sec=timeout_sec,
            sandbox_mode="local" if local_sandbox else "docker",
            require_container=not local_sandbox,
            on_progress=progress.update,
        )

    table = Table(
        title=(
            f"SWE-bench Results ({report.resolved_instances}/{report.evaluated_instances} resolved | "
            f"Resolve Rate {report.solve_rate * 100:.1f}% | "
            f"False Confidence {report.false_confidence_rate * 100:.1f}% | "
            f"Median Time {report.median_time_sec:.2f}s | Median Cost ${report.median_cost_usd:.4f})"
        )
    )
    table.add_column("Instance")
    table.add_column("Resolved")
    table.add_column("Patch")
    table.add_column("Attempts")
    table.add_column("Time")
    table.add_column("Cost")
    table.add_column("Failure Reason")
    for r in report.results:
        table.add_row(
            r.instance_id,
            "PASS" if r.resolved else "FAIL",
            "yes" if r.patch_applied else "no",
            str(r.attempts),
            f"{r.duration_sec:.2f}s",
            f"${r.cost_usd:.4f}",
            r.failure_reason[:60] or "-",
        )
    console.print(table)
    if report.results_path:
        console.print(f"[dim]Saved JSON report: {report.results_path}[/dim]")


@app.command("replay")
def replay_command(
    manifest: Annotated[Path | None, typer.Option("--manifest", help="Path to replay manifest (default benchmarks/replay_30.json)")] = None,
    subset: Annotated[int | None, typer.Option("--subset", min=1, help="Evaluate first N replay instances")] = None,
    backend: Annotated[str, typer.Option("--backend")] = "auto",
    work_root: Annotated[Path, typer.Option("--work-root")] = Path(".replay_work"),
    results_dir: Annotated[Path, typer.Option("--results-dir")] = Path("benchmarks/results"),
    max_cost_usd: Annotated[float, typer.Option("--max-cost-usd")] = 5.0,
    timeout_sec: Annotated[int, typer.Option("--timeout-sec")] = 240,
    max_attempts: Annotated[int, typer.Option("--max-attempts")] = 2,
    workers: Annotated[int, typer.Option("--workers", min=1, max=2)] = 1,
    skip_policy_triage: Annotated[bool, typer.Option("--skip-policy-triage/--run-policy-triage")] = True,
    local_sandbox: Annotated[bool, typer.Option("--local-sandbox", help="Offline unit-test override only")] = False,
) -> None:
    """Replay closed merged GitHub issues up to patch stage and grade against hidden tests."""
    settings = EngineSettings()
    backend_obj = resolve_backend(backend, settings=settings)
    specs = load_replay_manifest(manifest_path=manifest, subset=subset)
    with CliProgressDisplay(f"Running Replay Benchmark (n={len(specs)})") as progress:
        report = run_replay_benchmark(
            specs,
            backend=backend_obj,
            work_root=work_root,
            results_dir=results_dir,
            max_bench_cost_usd=max_cost_usd,
            per_instance_timeout_sec=timeout_sec,
            max_attempts=max_attempts,
            max_workers=workers,
            skip_policy_and_triage=skip_policy_triage,
            sandbox_mode="local" if local_sandbox else "docker",
            require_container=not local_sandbox,
            on_progress=progress.update,
        )

    table = Table(
        title=(
            f"Replay Summary ({report.resolved_instances}/{report.evaluated_instances} resolved | "
            f"Resolve Rate {report.resolve_rate * 100:.1f}% | "
            f"False Confidence {report.false_confidence_rate * 100:.1f}% | "
            f"Median Time {report.median_time_sec:.2f}s | Median Cost ${report.median_cost_usd:.4f})"
        )
    )
    table.add_column("Instance")
    table.add_column("Lang")
    table.add_column("Resolved")
    table.add_column("Patch")
    table.add_column("Attempts")
    table.add_column("Wall Time")
    table.add_column("Stage Times", overflow="fold", min_width=18)
    table.add_column("Est. Cost")
    table.add_column("Failure Reason")
    for r in report.results:
        table.add_row(
            r.instance_id,
            r.language,
            "PASS" if r.resolved else "FAIL",
            "yes" if r.patch_applied else "no",
            str(r.attempts),
            f"{r.wall_time_sec:.2f}s",
            _format_stage_durations(r.stage_durations_sec),
            f"${r.estimated_cost_usd:.4f}",
            (f"[{r.failure_category}] " if r.failure_category else "") + (r.failure_reason[:45] or "-"),
        )
    console.print(table)
    if report.results_path:
        console.print(f"[dim]Saved JSON report: {report.results_path}[/dim]")


@app.command("kill-switch")
def kill_switch(
    enable: Annotated[bool, typer.Option("--on/--off")] = True,
    reason: Annotated[str, typer.Option("--reason")] = "Operator triggered global kill switch",
) -> None:
    """Enable or disable the global emergency kill switch stopping all writes immediately."""
    store = RunStore(EngineSettings().db_path)
    store.set_global_kill(enable, reason=reason if enable else "")
    state = "ACTIVE (ALL WRITES HALTED)" if enable else "OFF"
    console.print(f"[bold]Global kill switch:[/bold] {state}")


@app.command()
def pause(
    repo: Annotated[str, typer.Argument(help="Repository owner/name")],
    reason: Annotated[str, typer.Option("--reason")] = "Paused by operator",
) -> None:
    """Pause automated runs and submissions for a single repository."""
    store = RunStore(EngineSettings().db_path)
    store.set_repo_paused(repo, True, reason=reason)
    console.print(f"[yellow]Paused {repo}:[/yellow] {reason}")


@app.command()
def resume(repo: Annotated[str, typer.Argument(help="Repository owner/name")]) -> None:
    """Resume automated activity for a paused repository."""
    store = RunStore(EngineSettings().db_path)
    store.set_repo_paused(repo, False)
    console.print(f"[green]Resumed {repo}[/green]")


@app.command()
def reconcile(run_id: Annotated[str, typer.Argument()]) -> None:
    """Reconcile an interrupted run against live GitHub PR state without creating duplicates."""
    with _pipeline_session() as (_, _, pipe):
        try:
            run_obj = pipe.reconcile_run(run_id)
        except (KeyError, GitHubAPIError) as exc:
            console.print(f"[red]Reconcile failed:[/red] {exc}")
            raise typer.Exit(code=1) from exc
    console.print(
        f"Run {run_obj.run_id} | status={run_obj.status.value} | PR={run_obj.pr_url or '-'}"
    )


@app.command("audit-log")
def audit_log(
    run_id: Annotated[str | None, typer.Option("--run-id")] = None,
    limit: Annotated[int, typer.Option("--limit")] = 25,
) -> None:
    """Inspect immutable, secret-redacted external write audit log entries."""
    store = RunStore(EngineSettings().db_path)
    events = store.list_audit_events(run_id=run_id, limit=limit)
    for ev in events:
        console.print(
            f"[{ev['ts']}] run={ev['run_id']} action={ev['action']} repo={ev['repo_full_name']} approval={ev['approval_status']}"
        )


@app.command("backup-db")
def backup_db(dest: Annotated[Path, typer.Option("--dest")] = Path("./backups/oss-contrib-backup.sqlite")) -> None:
    """Create a consistent SQLite backup (`L09`)."""
    store = RunStore(EngineSettings().db_path)
    saved = store.backup_database(dest)
    console.print(f"[green]Backed up database to:[/green] {saved}")


@app.command("restore-db")
def restore_db(backup_path: Annotated[Path, typer.Argument(help="Backup SQLite file to restore")]) -> None:
    """Restore the local RunStore SQLite database from backup after integrity verification (`L09`)."""
    target = EngineSettings().db_path
    restored = RunStore.restore_database(backup_path, target)
    console.print(f"[green]Restored verified backup into:[/green] {restored}")


@app.command()
def preflight(
    strict: Annotated[bool, typer.Option("--strict/--no-strict")] = False,
    online: Annotated[bool, typer.Option("--online/--no-online")] = True,
) -> None:
    """Verify git, Docker engine, sandbox image, GitHub auth, backends, and log results to live stream."""
    settings = EngineSettings()
    store = RunStore(settings.db_path)
    report = run_system_preflight(
        settings,
        store=store,
        verify_github_online=online,
        log_events=True,
    )
    table = Table(title="OSS Contrib Engine Preflight")
    table.add_column("Check", style="bold")
    table.add_column("Required")
    table.add_column("Status")
    table.add_column("Details")
    for chk in report["checks"]:
        badge = "[green]PASS[/green]" if chk["ok"] else ("[red]FAIL[/red]" if chk["required"] else "[yellow]WARN[/yellow]")
        table.add_row(chk["name"], "yes" if chk["required"] else "optional", badge, chk["detail"])
    console.print(table)
    console.print(f"[bold]{report['summary']}[/bold]")
    if strict and not report["passed"]:
        raise typer.Exit(code=1)


@app.command()
def dashboard(
    host: Annotated[str, typer.Option("--host")] = "127.0.0.1",
    port: Annotated[int, typer.Option("--port")] = 8765,
    autopilot: Annotated[bool, typer.Option("--autopilot/--no-autopilot")] = False,
    mode: Annotated[SubmissionMode, typer.Option("--mode")] = SubmissionMode.REVIEW_GATE,
    language: Annotated[str, typer.Option("--language")] = "python",
    repo: Annotated[str | None, typer.Option("--repo")] = None,
    issue: Annotated[int | None, typer.Option("--issue")] = None,
    interval_sec: Annotated[int, typer.Option("--interval-sec")] = 300,
    watch_only: Annotated[bool, typer.Option("--watch-only")] = False,
) -> None:
    """Launch the local FastAPI live dashboard (optionally preflight-gated autopilot)."""
    settings = EngineSettings()
    if host not in ("127.0.0.1", "localhost", "::1") and not settings.get_dashboard_token():
        console.print(
            "[red]Refusing to bind non-loopback host without OSS_CONTRIB_DASHBOARD_TOKEN set.[/red]"
        )
        raise typer.Exit(code=2)
    store = RunStore(settings.db_path)
    ap_defaults: AutopilotStartRequest | None = None
    if autopilot:
        report = run_system_preflight(
            settings,
            store=store,
            verify_github_online=True,
            log_events=True,
        )
        console.print(f"[bold]Preflight:[/bold] {report['summary']}")
        if not report["passed"]:
            console.print("[red]Refusing to start autopilot because required preflight checks failed.[/red]")
            raise typer.Exit(code=1)
        ap_defaults = AutopilotStartRequest(
            mode=mode,
            language=language,
            interval_sec=interval_sec,
            watch_only=watch_only,
            explicit_repo=repo,
            issue_number=issue,
        )
    allowed = {"127.0.0.1", "localhost", "::1", "[::1]", host.lower()}
    web_app = create_dashboard_app(
        settings=settings,
        store=store,
        allowed_hosts=allowed,
        auto_start_autopilot=autopilot,
        autopilot_defaults=ap_defaults,
    )
    uvicorn.run(web_app, host=host, port=port)


@app.command("reset")
def reset_state(
    delete_forks: Annotated[bool, typer.Option("--delete-forks/--no-delete-forks")] = False,
    close_prs: Annotated[bool, typer.Option("--close-prs/--no-close-prs")] = True,
) -> None:
    """Clear all local runs, workspaces, artifacts, locks, and optionally remote forks/open PRs."""
    settings = EngineSettings()
    store = RunStore(settings.db_path)
    tok = settings.get_github_token()
    gh = GitHubClient(token=tok, max_retries=settings.github_retries) if (delete_forks or close_prs) else None
    try:
        res = reset_all_engine_state(
            store,
            settings,
            github=gh,
            delete_remote_forks=delete_forks,
            close_open_prs=close_prs,
        )
    finally:
        if gh is not None:
            gh.close()
    console.print(
        f"[green]Local reset complete:[/green] cleared {sum(res['cleared_tables'].values())} DB rows, "
        f"removed {res['removed_paths_count']} workspace/artifact entries."
    )
    if res["deleted_forks"]:
        console.print(f"[green]Deleted remote forks:[/green] {', '.join(res['deleted_forks'])}")
    if res["fork_delete_errors"]:
        for err in res["fork_delete_errors"]:
            console.print(f"[yellow]Remote cleanup note ({err['target']}):[/yellow] {err['error']}")


if __name__ == "__main__":
    app()
