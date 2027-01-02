"""BM25 + signal-boosted repository localization, large-file slicing, and conventions extraction."""

from __future__ import annotations

import ast
import concurrent.futures
import math
import os
import re
import subprocess
import threading
from collections import Counter
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from oss_contrib.models import RepoGuidelines

_SKIP_DIRS = {
    ".git",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
    "dist",
    "build",
    "target",
    "vendor",
    "third_party",
    "migrations",
}

_SKIP_FILENAMES = {
    "package-lock.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "poetry.lock",
    "cargo.lock",
    "uv.lock",
}

_SKIP_EXTENSIONS = {
    ".lock",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".ico",
    ".svg",
    ".pdf",
    ".woff",
    ".woff2",
    ".ttf",
    ".eot",
    ".pyc",
    ".pyo",
    ".so",
    ".dll",
    ".dylib",
    ".exe",
    ".whl",
    ".zip",
    ".tar",
    ".gz",
    ".bz2",
    ".7z",
    ".db",
    ".sqlite",
    ".sqlite3",
    ".map",
}

_CODE_EXTENSIONS = {".py", ".ts", ".tsx", ".js", ".jsx", ".go", ".rs"}
_CONFIG_DOC_EXTENSIONS = {".md", ".rst", ".txt", ".toml", ".json", ".yaml", ".yml"}
_SOURCE_EXTENSIONS = _CODE_EXTENSIONS | _CONFIG_DOC_EXTENSIONS
_LARGE_AST_LIMIT_BYTES = 262144

_PY_FAST_SYMBOL_RE = re.compile(
    r"^\s*(?:async\s+)?(?:def|class)\s+([A-Za-z_][A-Za-z0-9_]*)",
    re.MULTILINE,
)
_JS_TS_SYMBOL_RE = re.compile(
    r"^\s*(?:export\s+)?(?:async\s+)?(?:function|class|interface|type)\s+([A-Za-z_][A-Za-z0-9_]*)",
    re.MULTILINE,
)
_GO_SYMBOL_RE = re.compile(
    r"^\s*(?:func\s+(?:\([^)]+\)\s+)?|type\s+)([A-Za-z_][A-Za-z0-9_]*)",
    re.MULTILINE,
)
_RUST_SYMBOL_RE = re.compile(
    r"^\s*(?:pub\s+)?(?:async\s+)?(?:fn|struct|enum|trait|impl)\s+([A-Za-z_][A-Za-z0-9_]*)",
    re.MULTILINE,
)

_TRACEBACK_PATH_RE = re.compile(
    r'(?:File\s+"([^"\n]+)",\s+line\s+\d+|([A-Za-z0-9_./\\-]+\.(?:py|js|ts|tsx|jsx|go|rs)):(?:\d+))'
)
_BACKTICK_ID_RE = re.compile(r"`([A-Za-z_][A-Za-z0-9_.]{2,80})`")
_QUOTED_STR_RE = re.compile(r"""["']([^"'\n]{6,80})["']""")

_INDEX_CACHE_LOCK = threading.Lock()
_REPO_INDEX_CACHE: dict[tuple[str, str], dict[str, Any]] = {}


class RepoMapResult(BaseModel):
    """Compact structural summary and ranked file snippets for a repository."""

    indexed_files: int = 0
    top_files: list[str] = Field(default_factory=list)
    map_text: str = ""
    snippets: dict[str, str] = Field(default_factory=dict)
    file_reasons: dict[str, list[str]] = Field(default_factory=dict)
    ranked_files: list[dict[str, Any]] = Field(default_factory=list)


def _should_skip_relpath(rel: str) -> bool:
    norm = rel.replace("\\", "/").lstrip("./")
    if not norm:
        return True
    parts = norm.split("/")
    if any(part.lower() in _SKIP_DIRS for part in parts[:-1]):
        return True
    name_low = parts[-1].lower()
    if name_low in _SKIP_FILENAMES:
        return True
    if name_low.endswith((".min.js", ".min.css")):
        return True
    suffix = Path(name_low).suffix.lower()
    if suffix in _SKIP_EXTENSIONS:
        return True
    return suffix not in _SOURCE_EXTENSIONS


def _extract_python_symbols(content: str, *, fast_only: bool = False) -> tuple[list[str], list[str], list[str]]:
    symbols: list[str] = []
    imports: list[str] = []
    names: list[str] = []
    if fast_only:
        for m in _PY_FAST_SYMBOL_RE.findall(content)[:20]:
            symbols.append(m)
            names.append(m)
        return symbols, imports, names
    try:
        tree = ast.parse(content)
    except SyntaxError:
        for m in _PY_FAST_SYMBOL_RE.findall(content)[:20]:
            symbols.append(m)
            names.append(m)
        return symbols, imports, names

    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.append(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imports.append(node.module)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            args = [a.arg for a in node.args.args[:6]]
            prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
            symbols.append(f"{prefix} {node.name}({', '.join(args)})")
            names.append(node.name)
        elif isinstance(node, ast.ClassDef):
            methods = [
                m.name
                for m in node.body
                if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))
            ][:6]
            suffix = f" [{', '.join(methods)}]" if methods else ""
            symbols.append(f"class {node.name}{suffix}")
            names.append(node.name)
            names.extend(methods)
    return symbols, imports, names


def _extract_symbols(path: Path, content: str, *, fast_only: bool = False) -> tuple[list[str], list[str], list[str]]:
    suffix = path.suffix.lower()
    if suffix == ".py":
        return _extract_python_symbols(content, fast_only=fast_only)
    if suffix in (".ts", ".tsx", ".js", ".jsx"):
        names = _JS_TS_SYMBOL_RE.findall(content)[:20]
        if fast_only:
            return [f"decl {m}" for m in names], [], names
        lines: list[str] = []
        for raw_line in content.splitlines():
            stripped = raw_line.strip()
            if re.match(r"^(?:export\s+)?(?:async\s+)?(?:function|class|interface|type)\s+", stripped):
                lines.append(stripped.split("{")[0].strip()[:90])
                if len(lines) >= 12:
                    break
        return lines or [f"decl {m}" for m in names], [], names
    if suffix == ".go":
        names = _GO_SYMBOL_RE.findall(content)[:20]
        return [f"go {m}" for m in names], [], names
    if suffix == ".rs":
        names = _RUST_SYMBOL_RE.findall(content)[:20]
        return [f"rs {m}" for m in names], [], names
    return [], [], []


_FAST_TOKEN_RE = re.compile(r"[A-Za-z0-9_]{2,}")


def _tokenize_terms(text: str, *, fast_only: bool = False) -> list[str]:
    if fast_only:
        return [tok.lower() for tok in _FAST_TOKEN_RE.findall(text)]
    out: list[str] = []
    for tok in _FAST_TOKEN_RE.findall(text):
        low = tok.lower()
        out.append(low)
        for sub in re.split(r"_+", tok):
            for camel in re.findall(r"[A-Z]?[a-z0-9]+|[A-Z]+(?=[A-Z]|$)", sub):
                clow = camel.lower()
                if len(clow) >= 2 and clow != low:
                    out.append(clow)
    return out


def _list_repo_files(root_resolved: Path) -> tuple[list[str], str]:
    """List repo files via `git ls-files` (respecting .gitignore) or os.walk fallback."""
    if (root_resolved / ".git").exists():
        head_res = subprocess.run(
            ["git", "-c", "core.fsmonitor=false", "rev-parse", "HEAD"],
            cwd=str(root_resolved),
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
        head_sha = head_res.stdout.strip() if head_res.returncode == 0 else ""
        ls_res = subprocess.run(
            [
                "git",
                "-c",
                "core.fsmonitor=false",
                "-c",
                "core.quotepath=false",
                "ls-files",
                "-z",
                "--cached",
                "--others",
                "--exclude-standard",
            ],
            cwd=str(root_resolved),
            capture_output=True,
            check=False,
            timeout=20,
        )
        if ls_res.returncode == 0:
            raw_paths = [
                p.decode("utf-8", errors="replace")
                for p in ls_res.stdout.split(b"\0")
                if p
            ]
            kept = [p for p in sorted(set(raw_paths)) if not _should_skip_relpath(p)]
            return kept, head_sha

    kept_walk: list[str] = []
    for walk_root, dirs, filenames in os.walk(root_resolved, followlinks=False):
        dirs[:] = sorted(
            d for d in dirs if d.lower() not in _SKIP_DIRS and not (Path(walk_root) / d).is_symlink()
        )
        wr_path = Path(walk_root)
        rel_dir = wr_path.relative_to(root_resolved).as_posix()
        prefix = "" if rel_dir == "." else f"{rel_dir}/"
        for fn in sorted(filenames):
            rel = f"{prefix}{fn}"
            if not _should_skip_relpath(rel):
                kept_walk.append(rel)
    return kept_walk, ""


def _build_or_get_index(root_resolved: Path, *, max_files: int | None = None) -> dict[str, Any]:
    rel_files, head_sha = _list_repo_files(root_resolved)
    if max_files is not None:
        rel_files = rel_files[:max_files]
    cache_key = (str(root_resolved), f"{head_sha}:{len(rel_files)}")
    if head_sha:
        with _INDEX_CACHE_LOCK:
            cached = _REPO_INDEX_CACHE.get(cache_key)
        if cached is not None:
            return cached

    fast_mode = len(rel_files) > 1000
    docs: list[dict[str, Any]] = []
    df: Counter[str] = Counter()
    import_mentions: Counter[str] = Counter()

    def _process_one(rel: str) -> dict[str, Any] | None:
        p = root_resolved / rel
        if not fast_mode and p.is_symlink():
            return None
        try:
            if fast_mode:
                with p.open("r", encoding="utf-8", errors="replace") as fh:
                    content = fh.read(8192)
                is_large = len(content) >= 8192
            else:
                st = p.stat()
                is_large = st.st_size > _LARGE_AST_LIMIT_BYTES
                if is_large:
                    with p.open("r", encoding="utf-8", errors="replace") as fh:
                        content = fh.read(65536)
                else:
                    content = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None

        symbols, imports, sym_names = _extract_symbols(
            p, content, fast_only=(fast_mode or is_large)
        )
        path_tokens = _tokenize_terms(rel, fast_only=fast_mode)
        sym_tokens = _tokenize_terms(" ".join(sym_names), fast_only=fast_mode)
        content_tokens = _tokenize_terms(content[: (8192 if fast_mode else 24000)], fast_only=fast_mode)
        tf: Counter[str] = Counter()
        for t in path_tokens:
            tf[t] += 3
        for t in sym_tokens:
            tf[t] += 3
        for t in content_tokens:
            tf[t] += 1
        return {
            "path": rel,
            "stem": Path(rel).stem.lower(),
            "symbols": symbols,
            "symbol_names_lower": {s.lower() for s in sym_names},
            "imports": imports,
            "tf": tf,
            "doc_len": sum(tf.values()) or 1,
        }

    if len(rel_files) > 200:
        with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
            raw_docs = list(pool.map(_process_one, rel_files))
    else:
        raw_docs = [_process_one(r) for r in rel_files]

    for doc in raw_docs:
        if doc is None:
            continue
        for imp in doc.pop("imports"):
            import_mentions[imp.split(".")[-1].lower()] += 1
        for term in doc["tf"]:
            df[term] += 1
        docs.append(doc)

    avg_len = sum(d["doc_len"] for d in docs) / max(1, len(docs))
    index_obj = {
        "docs": docs,
        "df": df,
        "n_docs": len(docs),
        "avg_len": avg_len or 1.0,
        "import_mentions": import_mentions,
    }
    if head_sha:
        with _INDEX_CACHE_LOCK:
            _REPO_INDEX_CACHE[cache_key] = index_obj
    return index_obj


def _slice_large_file(path: Path, query_terms: list[str], sym_hits: set[str], max_chars: int) -> str:
    try:
        content = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    if len(content) <= max_chars:
        return content
    lines = content.splitlines()
    needles = [t for t in (list(sym_hits) + query_terms) if len(t) >= 4][:12]
    hit_windows: list[tuple[int, int]] = []
    for idx, ln in enumerate(lines):
        low = ln.lower()
        if any(n in low for n in needles):
            hit_windows.append((max(0, idx - 25), min(len(lines), idx + 35)))
            if len(hit_windows) >= 6:
                break
    if not hit_windows:
        return content[:max_chars] + "\n... [truncated]"

    hit_windows.sort()
    merged: list[list[int]] = []
    for s, e in hit_windows:
        if not merged or s > merged[-1][1]:
            merged.append([s, e])
        else:
            merged[-1][1] = max(merged[-1][1], e)
    chunks: list[str] = []
    for s, e in merged:
        block = "\n".join(f"{i + 1}: {lines[i]}" for i in range(s, e))
        chunks.append(block)
    sliced = "\n...\n".join(chunks)
    if len(sliced) > max_chars:
        sliced = sliced[:max_chars] + "\n... [sliced]"
    return sliced


def build_repo_map(
    repo_dir: Path,
    *,
    query_text: str = "",
    max_files: int | None = None,
    top_k_files: int = 8,
    max_map_chars: int = 4500,
    max_snippet_chars: int = 5000,
) -> RepoMapResult:
    """Index full repository via BM25 + traceback/symbol/git-grep/churn signals and slice large files."""
    root_resolved = repo_dir.resolve()
    index = _build_or_get_index(root_resolved, max_files=max_files)
    docs: list[dict[str, Any]] = index["docs"]
    df: Counter[str] = index["df"]
    n_docs: int = index["n_docs"]
    avg_len: float = index["avg_len"]
    import_mentions: Counter[str] = index["import_mentions"]

    query_terms = list(dict.fromkeys(_tokenize_terms(query_text)))
    query_term_set = set(query_terms)

    tb_paths: set[str] = set()
    for m in _TRACEBACK_PATH_RE.finditer(query_text):
        raw_p = (m.group(1) or m.group(2) or "").replace("\\", "/").lstrip("./").lower()
        if raw_p:
            tb_paths.add(raw_p)
    backtick_ids = {m.lower() for m in _BACKTICK_ID_RE.findall(query_text)}
    quoted_strs = [m.strip() for m in _QUOTED_STR_RE.findall(query_text) if " " in m or len(m) >= 8][:4]

    git_grep_hits: set[str] = set()
    churn_counts: Counter[str] = Counter()
    if (root_resolved / ".git").exists():
        for qstr in quoted_strs:
            gr = subprocess.run(
                ["git", "-c", "core.fsmonitor=false", "grep", "-l", "-F", "--", qstr],
                cwd=str(root_resolved),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=8,
            )
            if gr.returncode == 0:
                for ln in gr.stdout.splitlines():
                    if ln.strip():
                        git_grep_hits.add(ln.strip().replace("\\", "/"))
        ch = subprocess.run(
            ["git", "-c", "core.fsmonitor=false", "log", "-n", "30", "--name-only", "--pretty=format:"],
            cwd=str(root_resolved),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=8,
        )
        if ch.returncode == 0:
            for ln in ch.stdout.splitlines():
                if ln.strip():
                    churn_counts[ln.strip().replace("\\", "/")] += 1

    k1 = 1.5
    b = 0.75
    scored: list[dict[str, Any]] = []
    q_lower = query_text.lower()

    for d in docs:
        rel = d["path"]
        rel_low = rel.lower()
        tf: Counter[str] = d["tf"]
        dl = d["doc_len"]
        bm25 = 0.0
        for q in query_terms:
            f = tf.get(q, 0)
            if f <= 0:
                continue
            doc_freq = df.get(q, 0)
            idf = math.log(1.0 + (n_docs - doc_freq + 0.5) / (doc_freq + 0.5))
            bm25 += idf * ((f * (k1 + 1.0)) / (f + k1 * (1.0 - b + b * (dl / avg_len))))

        score = bm25
        reasons: list[str] = []
        if bm25 > 0.0:
            reasons.append("BM25")

        if any(tb in rel_low or rel_low.endswith(tb) for tb in tb_paths):
            score += 80.0
            reasons.insert(0, "matched traceback")
        elif rel_low in q_lower:
            score += 45.0
            reasons.insert(0, "path in issue")

        sym_matches = d["symbol_names_lower"] & (backtick_ids | query_term_set)
        if sym_matches:
            exact_bt = d["symbol_names_lower"] & backtick_ids
            score += 35.0 if exact_bt else 20.0
            top_sym = min(exact_bt or sym_matches)
            reasons.insert(0, f"symbol {top_sym}")

        if rel in git_grep_hits:
            score += 40.0
            reasons.insert(0, "matched error string")

        churn = churn_counts.get(rel, 0)
        if churn > 0:
            score += min(churn * 1.5, 8.0)
            reasons.append("recent churn")

        score += min(import_mentions.get(d["stem"], 0) * 1.0, 6.0)
        suffix_low = Path(rel_low).suffix
        if suffix_low in {".md", ".rst", ".txt", ".yml", ".yaml"} and not any(
            k in q_lower for k in ("readme", "changelog", "workflow", "github action", "license")
        ):
            score *= 0.35
        if rel_low in {"pyproject.toml", "setup.py", "package.json", "cargo.toml", "go.mod"} and any(
            k in q_lower for k in ("build", "wheel", "free-threading", "dependency", "dependencies", "packaging", "pytest", "pyproject")
        ):
            score += 8.0
        scored.append({
            "path": rel,
            "stem": d["stem"],
            "symbols": d["symbols"],
            "sym_hits": sym_matches,
            "score": score,
            "reasons": reasons or ["indexed"],
        })

    scored.sort(key=lambda item: (-item["score"], item["path"]))
    top_stems = {
        item["stem"]
        for item in scored[:5]
        if item["score"] > 0 and not item["stem"].startswith("test_") and not item["stem"].endswith("_test")
    }
    for item in scored:
        st = item["stem"]
        if any(st in (f"test_{ts}", f"{ts}_test", f"{ts}.test") for ts in top_stems):
            item["score"] += 10.0
            if "related test" not in item["reasons"]:
                item["reasons"].append("related test")

    scored.sort(key=lambda item: (-item["score"], item["path"]))
    top_entries = scored[:top_k_files]

    map_lines: list[str] = [f"Repository Map ({len(docs)} indexed files via BM25 + signals):"]
    cur_chars = len(map_lines[0])
    for entry in scored:
        sym_str = " | ".join(entry["symbols"][:5])
        reason_str = ", ".join(entry["reasons"][:3])
        line = f"- {entry['path']} [{reason_str}]" + (f" :: {sym_str}" if sym_str else "")
        if cur_chars + len(line) + 1 > max_map_chars:
            break
        map_lines.append(line)
        cur_chars += len(line) + 1

    snippets: dict[str, str] = {}
    file_reasons: dict[str, list[str]] = {}
    ranked_files: list[dict[str, Any]] = []
    for entry in top_entries:
        rel = entry["path"]
        file_reasons[rel] = entry["reasons"]
        ranked_files.append({"path": rel, "score": round(entry["score"], 3), "reasons": entry["reasons"]})
        snippets[rel] = _slice_large_file(root_resolved / rel, query_terms, entry["sym_hits"], max_snippet_chars)

    return RepoMapResult(
        indexed_files=len(docs),
        top_files=[entry["path"] for entry in top_entries],
        map_text="\n".join(map_lines),
        snippets=snippets,
        file_reasons=file_reasons,
        ranked_files=ranked_files,
    )


def build_repo_conventions_block(
    repo_dir: Path,
    *,
    base_sha: str | None = None,
    github: Any = None,
    repo_full_name: str = "",
    guidelines: RepoGuidelines | None = None,
    replay_mode: bool = False,
    max_chars: int = 1500,
) -> str:
    """Build a compact <=1,500-char repository conventions summary (strictly <=base_sha in replay)."""
    lines: list[str] = []

    if not replay_mode and github is not None and repo_full_name and callable(getattr(github, "list_recent_merged_prs", None)):
        try:
            prs = github.list_recent_merged_prs(repo_full_name, limit=10) or []
            if prs:
                titles = [str(p.get("title") or "") for p in prs[:10]]
                conv_cnt = sum(
                    1
                    for t in titles
                    if re.match(r"^(?:feat|fix|chore|docs|refactor|test|ci)(?:\([^)]+\))?:", t, re.IGNORECASE)
                )
                lines.append(f"- Recent merged PRs ({len(prs)}): conventional_titles={conv_cnt}/{len(prs)}")
                lines.append("- Sample PR titles: " + "; ".join(t[:60] for t in titles[:4]))
        except (OSError, ValueError, RuntimeError):
            lines = []

    if not lines and (repo_dir / ".git").exists():
        rev_ref = base_sha.strip() if (replay_mode and base_sha) else (base_sha.strip() if base_sha else "HEAD")
        log_res = subprocess.run(
            ["git", "-c", "core.fsmonitor=false", "log", rev_ref, "-n", "20", "--oneline"],
            cwd=str(repo_dir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=10,
        )
        if log_res.returncode == 0 and log_res.stdout.strip():
            commits = [ln.split(" ", 1)[1].strip() for ln in log_res.stdout.splitlines() if " " in ln]
            conv_cnt = sum(
                1
                for t in commits
                if re.match(r"^(?:feat|fix|chore|docs|refactor|test|ci)(?:\([^)]+\))?:", t, re.IGNORECASE)
            )
            lines.append(
                f"- Recent git history ({len(commits)} commits <= {rev_ref[:8]}): conventional_style={conv_cnt}/{len(commits)}"
            )
            lines.append("- Sample commit messages: " + "; ".join(t[:55] for t in commits[:4]))

    has_tests_dir = (repo_dir / "tests").is_dir() or (repo_dir / "test").is_dir()
    has_changelog = any((repo_dir / f).is_file() for f in ("CHANGELOG.md", "CHANGES.rst", "CHANGES.md"))
    lines.append(f"- Test location: {'tests/ directory' if has_tests_dir else 'root/co-located test_* files'}")
    lines.append(f"- Changelog present: {has_changelog}")
    if guidelines is not None:
        cmds = (guidelines.lint_commands + guidelines.test_commands)[:4]
        if cmds:
            lines.append(f"- Lint/Test commands: {', '.join(cmds)}")

    text = "\n".join(lines)
    return text[:max_chars]
