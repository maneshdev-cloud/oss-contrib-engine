# Adopted Components & Tooling Inventory

Every external tool or library evaluated before adoption: exact license, pinned version/commit, security advisory check, binary SHA-256 verification, and architectural rationale.

## Adopted Engine Dependencies & Binaries

| Component | Repository | License | Pinned Version / Commit | SHA-256 (Windows x64 Release) | Security Advisory Review | Rationale |
|---|---|---|---|---|---|---|
| **Betterleaks** | `betterleaks/betterleaks` | `MIT` | `v2.0.3` (`45718e11c55e712bfc1a0e066ba4f4aa49b362aa`) | `16a54819cfa171e42f71ff2814ae88c4bd6d29761b53d2c62b0d0b50f059b2f6` (`betterleaks_2.0.3_windows_x64.zip`) | `GHSA-93cv-92xc-php5` (git `textconv` RCE) fixed in `>= v1.10.0`. We invoke with `dir` / `--no-git` so repository git config/hooks never run. | Replaces 5-regex secret matching with mature pattern + entropy scanning on diffs/artifacts. |
| **OSV-Scanner** | `google/osv-scanner` | `Apache-2.0` | `v2.8.1` (`7d97fe7fec8ba838f71c995101ddfbe621e332cb`) | `aa70d283726977941ff7a0f227601f763b359b68d81f24e8514e7fe7b90809af` (`osv-scanner_windows_amd64.exe`) | 0 published GitHub advisories. | Scans both `oss-contrib-engine`'s `uv.lock` and added/modified target lockfiles for CVEs (`G09`/`G10`). |
| **OpenSSF Scorecard** | `ossf/scorecard` | `Apache-2.0` | `v5.7.0` (`3db5a7e5ca1fd8401e395d7c89322b3ae8fc0b47`) | `f050ec52248c434764e4f2228cba150151568b8bcc1c2b095d027afe0c32bea2` (`scorecard_5.7.0_windows_amd64.tar.gz`) | All 6 historical GHSAs (`GHSA-fm8f-fq23-92xp`, `GHSA-vphr-r3r5-mmfv`, `GHSA-f6hq-fqq8-mjq8`, etc.) fixed in `>= 5.7.0`. | Supplies objective supply-chain/CI/maintenance scoring via `api.securityscorecards.dev` and pinned CLI. |
| **SWE-bench** | `SWE-bench/SWE-bench` | `MIT` | `v5.0.1` (`87ab1f6ced28f75ba73ca899dc759b019310944a`) | Cloned into `.tools/SWE-bench` (`MIT`) | 0 published GitHub advisories. | Provides standard real-world historical bug tasks for anti-leakage benchmark evaluation. |

## Developer Workflow Plugins / Evaluated & Rejected Components

| Tool / Component | Decision | License & Security Notes | Rationale |
|---|---|---|---|
| `obra/superpowers` | Active in Antigravity IDE | `MIT`, `v7.1.0` (`522986d`), 0 advisories | Drives TDD, brainstorming, verification-before-completion workflows. |
| `trailofbits/skills` | Subset patterns adopted (6 of 40+) | `CC-BY-SA-4.0`, `main` `@ c8b88217`, 0 advisories | Applied audit rigor from `insecure-defaults`, `sharp-edges`, `differential-review`, `supply-chain-risk-auditor`, `agentic-actions-auditor`, `modern-python`; skipped unrelated DeFi/C++/Lean/Android plugins. |
| `oraios/serena` | Not coupled in core | Dual `MIT`/`GPL-3.0-or-later`, `v2.1.0` (`8fbaa08f`); 3 fixed RCE GHSAs (`<2.0.0`), open `#1942` | Kept out of core engine to preserve permissive core architecture and avoid LSP auto-activation on untrusted clones. |
| `anthropics/claude-agent-sdk-python` | Not adopted | `MIT`, `v0.2.205` (`6194733e`), fixed `GHSA-h4mw-j7qp-8mwm` | Vendor-specific (Claude only); kept our multi-backend abstraction (`codex`, `claude`, `agy`, `llm_api`). |
| `SWE-agent/SWE-ReX` | Not adopted natively on Windows | `MIT`, `v1.4.0` (`5c995c36`), 0 advisories | Depends on Unix `pexpect` and Linux/Modal containers; kept hardened `DockerSandbox` / local bounds. |
| `github/github-mcp-server` | Optional interactive inspection (`readonly`) | `MIT`, `v2.4.2` (`abadc771`); `GHSA-w4q6-qw23-4rg7` DoS note | Engine uses typed `GitHubClient` (`httpx`) with explicit scope/quota/ETag/idempotency controls; `X-MCP-Lockdown` omitted for OSS community discovery. |
