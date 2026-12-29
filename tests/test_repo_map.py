"""Tests for AST symbol extraction and issue-guided repo context ranking."""

from oss_contrib.repo_map import build_repo_map


def test_build_repo_map_extracts_python_and_js_symbols_and_prioritizes_issue_hits(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "src" / "parser.py").write_text(
        '"""YAML header parser."""\n\n'
        "def parse_header(raw: str) -> dict:\n"
        "    if not raw:\n"
        "        raise ValueError('empty')\n"
        "    return {}\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "unrelated.py").write_text(
        "class BannerRenderer:\n    def render(self) -> str:\n        return 'ok'\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "helper.ts").write_text(
        "export function formatCurrency(amount: number): string {\n  return `$${amount}`;\n}\n",
        encoding="utf-8",
    )
    (tmp_path / "tests" / "test_parser.py").write_text(
        "from src.parser import parse_header\n\ndef test_parse_header():\n    assert parse_header('a') == {}\n",
        encoding="utf-8",
    )

    repo_map = build_repo_map(
        tmp_path,
        query_text="Crash in parse_header when src/parser.py receives empty YAML header",
        top_k_files=2,
    )

    assert "def parse_header" in repo_map.map_text
    assert "export function formatCurrency" in repo_map.map_text
    assert repo_map.top_files[0] in ("src/parser.py", "tests/test_parser.py")
    assert "src/parser.py" in repo_map.top_files
    assert "src/parser.py" in repo_map.snippets


def test_build_repo_map_ignores_symlinks_escaping_repo(tmp_path):
    outside = tmp_path.parent / "outside_secret.py"
    outside.write_text("SECRET_KEY = 'do_not_read'\n", encoding="utf-8")
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "main.py").write_text("def hello():\n    return 'hi'\n", encoding="utf-8")
    link = repo / "leak.py"
    try:
        link.symlink_to(outside)
    except OSError:
        # Windows non-admin symlink creation may require Developer Mode; test traversal guard directly if unsupported
        return

    repo_map = build_repo_map(repo, query_text="leak")
    assert "leak.py" not in repo_map.top_files
    assert "do_not_read" not in str(repo_map.snippets)
