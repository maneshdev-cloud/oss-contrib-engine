"""AST and regex symbol indexing with issue-guided relevance ranking and symlink safety."""

from __future__ import annotations

import ast
import os
import re
from pathlib import Path

from pydantic import BaseModel, Field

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
}

_CODE_EXTENSIONS = {".py", ".ts", ".tsx", ".js", ".jsx", ".go", ".rs"}
_CONFIG_DOC_EXTENSIONS = {".md", ".toml", ".json", ".yaml", ".yml"}
_SOURCE_EXTENSIONS = _CODE_EXTENSIONS | _CONFIG_DOC_EXTENSIONS
_MAX_INDEX_FILE_BYTES = 131072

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


class RepoMapResult(BaseModel):
    """Compact structural summary and ranked file snippets for a repository."""

    indexed_files: int = 0
    top_files: list[str] = Field(default_factory=list)
    map_text: str = ""
    snippets: dict[str, str] = Field(default_factory=dict)


def _extract_python_symbols(content: str) -> tuple[list[str], list[str]]:
    symbols: list[str] = []
    imports: list[str] = []
    try:
        tree = ast.parse(content)
    except SyntaxError:
        return symbols, imports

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
        elif isinstance(node, ast.ClassDef):
            methods = [
                m.name
                for m in node.body
                if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))
            ][:6]
            suffix = f" [{', '.join(methods)}]" if methods else ""
            symbols.append(f"class {node.name}{suffix}")
    return symbols, imports


def _extract_symbols(path: Path, content: str) -> tuple[list[str], list[str]]:
    suffix = path.suffix.lower()
    if suffix == ".py":
        return _extract_python_symbols(content)
    if suffix in (".ts", ".tsx", ".js", ".jsx"):
        syms = [f"export/decl {m}" for m in _JS_TS_SYMBOL_RE.findall(content)[:12]]
        lines: list[str] = []
        for raw_line in content.splitlines():
            stripped = raw_line.strip()
            if re.match(r"^(?:export\s+)?(?:async\s+)?(?:function|class|interface|type)\s+", stripped):
                lines.append(stripped.split("{")[0].strip()[:90])
                if len(lines) >= 12:
                    break
        return lines or syms, []
    if suffix == ".go":
        return [f"go {m}" for m in _GO_SYMBOL_RE.findall(content)[:12]], []
    if suffix == ".rs":
        return [f"rs {m}" for m in _RUST_SYMBOL_RE.findall(content)[:12]], []
    return [], []


def _tokenize_query(text: str) -> set[str]:
    tokens = set(re.findall(r"[A-Za-z0-9_./-]{3,}", text.lower()))
    expanded: set[str] = set()
    for tok in tokens:
        expanded.add(tok)
        for part in re.split(r"[_./-]+", tok):
            if len(part) >= 3:
                expanded.add(part)
    return expanded


def build_repo_map(
    repo_dir: Path,
    *,
    query_text: str = "",
    max_files: int = 200,
    top_k_files: int = 6,
    max_map_chars: int = 4500,
    max_snippet_chars: int = 5000,
) -> RepoMapResult:
    """Index repository symbols/imports and rank files by relevance to query_text."""
    root_resolved = repo_dir.resolve()
    code_files: list[Path] = []
    other_files: list[Path] = []

    for walk_root, dirs, filenames in os.walk(root_resolved, followlinks=False):
        dirs[:] = sorted(
            d for d in dirs if d not in _SKIP_DIRS and not (Path(walk_root) / d).is_symlink()
        )
        for fn in sorted(filenames):
            p = Path(walk_root) / fn
            if p.is_symlink():
                continue
            try:
                resolved = p.resolve()
                if not resolved.is_relative_to(root_resolved):
                    continue
                if resolved.stat().st_size > _MAX_INDEX_FILE_BYTES:
                    continue
            except OSError:
                continue
            suffix = p.suffix.lower()
            if suffix in _CODE_EXTENSIONS:
                code_files.append(p)
            elif suffix in _CONFIG_DOC_EXTENSIONS:
                other_files.append(p)

    all_files = (code_files + other_files)[:max_files]
    query_tokens = _tokenize_query(query_text)
    file_entries: list[dict] = []
    import_mentions: dict[str, int] = {}

    for p in all_files:
        rel = p.relative_to(root_resolved).as_posix()
        try:
            content = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        symbols, imports = _extract_symbols(p, content)
        for imp in imports:
            last = imp.split(".")[-1].lower()
            import_mentions[last] = import_mentions.get(last, 0) + 1

        rel_lower = rel.lower()
        stem_lower = p.stem.lower()
        sym_text = " ".join(symbols).lower()
        content_lower = content[:12000].lower()

        score = 0.0
        if rel_lower in query_text.lower():
            score += 50.0
        for tok in query_tokens:
            if tok in rel_lower:
                score += 12.0
            if tok in sym_text:
                score += 10.0
            elif tok in content_lower:
                score += 3.0

        file_entries.append(
            {
                "path": rel,
                "stem": stem_lower,
                "symbols": symbols,
                "content": content,
                "score": score,
            }
        )

    for entry in file_entries:
        centrality = import_mentions.get(entry["stem"], 0)
        entry["score"] += min(centrality * 2.0, 10.0)

    file_entries.sort(key=lambda item: (-item["score"], item["path"]))

    map_lines: list[str] = [f"Repository Map ({len(file_entries)} indexed files):"]
    cur_chars = len(map_lines[0])
    for entry in file_entries:
        sym_str = " | ".join(entry["symbols"][:6])
        line = f"- {entry['path']}" + (f" :: {sym_str}" if sym_str else "")
        if cur_chars + len(line) + 1 > max_map_chars:
            break
        map_lines.append(line)
        cur_chars += len(line) + 1

    top_entries = file_entries[:top_k_files]
    snippets: dict[str, str] = {}
    for entry in top_entries:
        txt = entry["content"]
        if len(txt) > max_snippet_chars:
            txt = txt[:max_snippet_chars] + "\n... [truncated]"
        snippets[entry["path"]] = txt

    return RepoMapResult(
        indexed_files=len(file_entries),
        top_files=[entry["path"] for entry in top_entries],
        map_text="\n".join(map_lines),
        snippets=snippets,
    )
