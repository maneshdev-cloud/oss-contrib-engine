"""TDD tests for Chunk 4: BM25 localization, large-file slicing, gitignore, and conventions anti-leakage."""

from __future__ import annotations

import subprocess
from pathlib import Path

from oss_contrib.repo_map import build_repo_conventions_block, build_repo_map


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def test_1000_file_repo_zzz_ranks_in_top_3(tmp_path: Path) -> None:
    repo = tmp_path / "large_repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")

    for i in range(1000):
        sub = repo / f"aaa_{i // 100:02d}"
        sub.mkdir(exist_ok=True)
        (sub / f"mod_{i:04d}.py").write_text(f"def helper_{i}(x):\n    return x + {i}\n", encoding="utf-8")

    zzz = repo / "zzz" / "deep"
    zzz.mkdir(parents=True)
    (zzz / "checksum.py").write_text(
        "def compute_checksum_v9(payload: bytes) -> int:\n    return sum(payload) % 256\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init 1001 files")

    res = build_repo_map(
        repo,
        query_text="Bug in `compute_checksum_v9` when payload is empty",
        top_k_files=5,
    )
    assert res.indexed_files >= 1001
    assert "zzz/deep/checksum.py" in res.top_files[:3]


def test_traceback_path_and_quoted_error_boost(tmp_path: Path) -> None:
    repo = tmp_path / "tb_repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")

    (repo / "pkg" / "billing").mkdir(parents=True)
    (repo / "pkg" / "billing" / "invoice.py").write_text(
        "def finalize():\n    raise ValueError('InvoiceTotalMismatch')\n",
        encoding="utf-8",
    )
    (repo / "pkg" / "other.py").write_text("def other():\n    return 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")

    query = (
        'Traceback (most recent call last):\n'
        '  File "pkg/billing/invoice.py", line 2, in finalize\n'
        'ValueError: "InvoiceTotalMismatch"\n'
    )
    res = build_repo_map(repo, query_text=query, top_k_files=3)
    assert res.top_files[0] == "pkg/billing/invoice.py"
    assert any("traceback" in r.lower() for r in res.file_reasons.get("pkg/billing/invoice.py", []))


def test_large_file_slicing_around_matching_symbol(tmp_path: Path) -> None:
    repo = tmp_path / "big_file_repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")

    filler = "\n".join(f"def filler_{i}():\n    return {i}\n" for i in range(4500))
    target_fn = "\ndef target_needle_fn(val):\n    return val * 42\n"
    big_content = filler + target_fn
    assert len(big_content.encode("utf-8")) > 140000
    (repo / "huge_module.py").write_text(big_content, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "add huge module")

    res = build_repo_map(repo, query_text="Fix `target_needle_fn` multiplier", top_k_files=3)
    assert "huge_module.py" in res.top_files
    assert "target_needle_fn" in res.snippets["huge_module.py"]


def test_gitignore_respected_and_vendored_skipped(tmp_path: Path) -> None:
    repo = tmp_path / "gi_repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")

    (repo / ".gitignore").write_text("ignored_dir/\n*.secret.py\n", encoding="utf-8")
    (repo / "ignored_dir").mkdir()
    (repo / "ignored_dir" / "needle.py").write_text("def special_needle():\n    pass\n", encoding="utf-8")
    (repo / "foo.secret.py").write_text("def special_needle():\n    pass\n", encoding="utf-8")
    (repo / "vendor").mkdir()
    (repo / "vendor" / "lib.py").write_text("def special_needle():\n    pass\n", encoding="utf-8")
    (repo / "real_app.py").write_text("def special_needle():\n    return 1\n", encoding="utf-8")
    _git(repo, "add", ".gitignore", "vendor/lib.py", "real_app.py")
    _git(repo, "commit", "-m", "init")

    res = build_repo_map(repo, query_text="Fix special_needle", top_k_files=5)
    assert "real_app.py" in res.top_files
    assert "ignored_dir/needle.py" not in res.top_files
    assert "foo.secret.py" not in res.top_files
    assert "vendor/lib.py" not in res.top_files


def test_conventions_block_replay_no_leakage(tmp_path: Path) -> None:
    repo = tmp_path / "conv_repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")

    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "feat: initial base commit")
    base_sha = _git(repo, "rev-parse", "HEAD")

    # Future commit AFTER base_sha that must NEVER leak into replay conventions
    (repo / "app.py").write_text("x = 2\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "POST_FIX_LEAK_MARKER: secret future fix")

    block = build_repo_conventions_block(repo, base_sha=base_sha, replay_mode=True)
    assert len(block) <= 1500
    assert "POST_FIX_LEAK_MARKER" not in block
    assert "feat:" in block.lower() or "conventional" in block.lower()
