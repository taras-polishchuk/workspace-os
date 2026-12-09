"""Workspace OS validator invariants ported from the v1.1 shell implementation."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

__all__ = [
    "CheckResult",
    "Check",
    "INVARIANTS",
    "SPRINT_PATTERN_FILES_FOR_PRESERVE",
    "check_amendments",
    "check_authority_uniqueness",
    "check_bootstrap_coherence",
    "check_git_identity_overrides",
    "check_governance_references",
    "check_identity_drift",
    "check_mission_state_integrity",
    "check_operator_name_spelling",
    "check_path_integrity",
    "check_project_state_root",
    "check_release_policy",
    "check_symlink_integrity",
]


@dataclass(frozen=True)
class CheckResult:
    name: str
    status: str
    message: str
    details: tuple[str, ...] = ()

    @property
    def passed(self) -> bool:
        return self.status == "PASS"


Check = Callable[[Path], CheckResult | list[CheckResult]]
DISPLAY_MARKERS = ("(symlink)", "(this file)", "(legacy)", "(renamed", "(moved", "->", "  (")
# Workspace-root directories that are standalone products (own runtime, own
# .project-state). The validator skips these in project-state-root,
# mission-state-integrity, path-integrity, and operator-name-spelling.
# Populated by `set_product_boundaries()` before each run_validation; defaults
# to empty so legacy callers (and tests that don't care) see no change.
_PRODUCT_BOUNDARIES: set[str] = set()


def set_product_boundaries(names: Iterable[str]) -> None:
    """Set the list of workspace-root directory names that are standalone
    products and out of scope for wsos invariants.

    Called once at the start of `run_validation` from `workspace_os.policy`
    so the value is derived from a single source of truth
    (`policy.yaml -> product_boundaries`). Tests can call this directly.
    """
    global _PRODUCT_BOUNDARIES
    _PRODUCT_BOUNDARIES = {str(n) for n in names}


def is_in_product_boundary(path: Path, workspace: Path) -> bool:
    """True if `path` lives inside a workspace-root directory listed in
    `product_boundaries` (relative to `workspace`). Returns False for paths
    that *are* the boundary itself, e.g. `workspace/founderos-core` is
    considered the boundary, not "inside" it; we skip the boundary and
    everything below it.
    """
    if not _PRODUCT_BOUNDARIES:
        return False
    try:
        rel = path.resolve().relative_to(workspace.resolve())
    except (ValueError, OSError):
        return False
    parts = rel.parts
    return bool(parts) and parts[0] in _PRODUCT_BOUNDARIES


# Operator-home prefix. Hardcoded historically; centralised so that an
# operator working under a different home (e.g. /home/me, /Users/me) does
# not have to fork the validator. Override with WORKSPACE_OS_OPERATOR_HOME
# env var; defaults to /home/taras (the canonical host documented in
# GOVERNANCE/canonical-references.yaml).
_OPERATOR_HOME = os.environ.get("WORKSPACE_OS_OPERATOR_HOME", "/home/taras")
_OPERATOR_HOME_PREFIX = _OPERATOR_HOME.rstrip("/") + "/"
SKIP_DIRS = {
    ".git",
    "node_modules",
    "dist",
    "build",
    ".svelte-kit",
    ".cache",
    ".vercel",
    ".next",
    "__pycache__",
    "backups",
}

# Canonical 8-artifact Sprint Pattern (per Article VII). Re-exposed here
# so the validator's R14 PRESERVE emit step can detect the
# `sprint_pattern_incomplete` condition without importing mission.py.
SPRINT_PATTERN_FILES_FOR_PRESERVE = (
    "source-task.md",
    "progress.md",
    "decisions.md",
    "blockers.md",
    "artifacts.md",
    "environment.md",
    "execution-log.md",
    "final-report.md",
)


def _result(name: str, ok: bool, message: str, details: Iterable[str] = ()) -> CheckResult:
    return CheckResult(name, "PASS" if ok else "FAIL", message, tuple(details))


def _walk(root: Path):
    yield root
    if not root.is_dir():
        return
    try:
        for child in root.iterdir():
            if child.name in SKIP_DIRS:
                continue
            if child.is_dir() and not child.is_symlink():
                yield from _walk(child)
            else:
                yield child
    except (PermissionError, FileNotFoundError, OSError):
        return


def check_path_integrity(workspace: Path) -> CheckResult:
    index = workspace / "CONTEXT" / "workspace-index.json"
    if not index.is_file():
        return _result("path-integrity", False, f"workspace-index.json not found at {index}")
    try:
        data = json.loads(index.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return _result("path-integrity", False, f"workspace-index.json unreadable: {exc}")
    missing: list[str] = []

    def collect(value):
        if isinstance(value, dict):
            if "phantom" in str(value.get("reason", "")).lower():
                return
            for item in value.values():
                collect(item)
        elif isinstance(value, list):
            for item in value:
                collect(item)
        elif isinstance(value, str) and value.startswith(_OPERATOR_HOME_PREFIX):
            # Skip strings that point inside a declared product boundary
            # (e.g. /home/taras/projects/founderos-core/...): the boundary
            # owns its own filesystem, wsos path-integrity does not apply.
            if not _is_string_under_product_boundary(value, workspace):
                if (
                    not any(marker in value for marker in DISPLAY_MARKERS)
                    and not Path(value).exists()
                ):
                    missing.append(value)

    collect(data)
    if missing:
        return _result(
            "path-integrity",
            False,
            f"workspace-index.json: {len(missing)} missing paths",
            (f"MISSING: {p}" for p in missing),
        )
    return _result("path-integrity", True, "workspace-index.json: all load-bearing paths exist")


def _is_string_under_product_boundary(value: str, workspace: Path) -> bool:
    """String-form check for path-integrity: a literal like
    `/home/taras/projects/founderos-core/foo` is "under" the boundary iff
    `founderos-core` is declared in product_boundaries."""
    if not _PRODUCT_BOUNDARIES:
        return False
    try:
        rel = Path(value).resolve().relative_to(workspace.resolve())
    except (ValueError, OSError):
        return False
    parts = rel.parts
    return bool(parts) and parts[0] in _PRODUCT_BOUNDARIES


def check_bootstrap_coherence(workspace: Path) -> list[CheckResult]:
    paths = [
        workspace / "IDENTITY.md",
        workspace / "ARCHITECTURE.md",
        workspace / "GOVERNANCE" / "BOOTSTRAP.md",
        workspace / "CONTEXT" / "workspace-index.json",
    ]
    return [
        _result(
            "bootstrap",
            path.exists(),
            f"bootstrap: {path.name} resolves" if path.exists() else f"bootstrap: {path} missing",
        )
        for path in paths
    ]


def _authority_count(workspace: Path, filename: str) -> int:
    return sum(1 for path in _walk(workspace) if path.name == filename and path.is_file())


def check_authority_uniqueness(workspace: Path) -> list[CheckResult]:
    results = []
    for filename in ("EngineeringIdentity.md", "system-graph.md", "AGENT-REGISTRY.md"):
        count = _authority_count(workspace, filename)
        message = (
            f"authority: exactly 1 {filename}"
            if count == 1
            else f"authority: {count} {filename} files (expected 1)"
        )
        results.append(_result("authority", count == 1, message))
    return results


def check_symlink_integrity(workspace: Path) -> list[CheckResult]:
    results = []
    for name in ("IDENTITY.md", "ARCHITECTURE.md"):
        path = workspace / name
        if not path.is_symlink():
            results.append(_result("symlink", False, f"symlink: {name} is not a symlink"))
            continue
        target = os.readlink(path)
        results.append(
            _result(
                "symlink",
                path.exists(),
                f"symlink: {name} -> {target} ({'resolves' if path.exists() else 'broken'})",
            )
        )
    return results


def check_identity_drift(workspace: Path) -> CheckResult:
    governance, context = workspace / "GOVERNANCE", workspace / "CONTEXT"
    audit = workspace / "ARCHIVE" / "audits" / "IDENTITY-AUTHORITY-MAP-ARCHIVED-2026-06-27.md"
    files = (
        list(governance.glob("*.md"))
        + list(context.glob("*.md"))
        + [context / "workspace-index.json"]
    )
    patterns = [
        re.compile(r"\bI am (an?|the) [A-Z][^.]*(engineer|developer|architect|founder)", re.I),
        re.compile(
            r"\bTaras (Polishchuk is|is) (an?|the) [A-Z][^.]*(engineer|developer|architect|founder)",
            re.I,
        ),
        re.compile(r"engineering identity:\s+\S", re.I),
        re.compile(r"\bcore competency:\s+\S", re.I),
        re.compile(r"\bI am Taras Polishchuk", re.I),
    ]
    hits = []
    for path in files:
        if path == audit or not path.exists():
            continue
        for lineno, line in enumerate(path.read_text(errors="replace").splitlines(), 1):
            if line.startswith("    ") or line.lstrip().startswith("```"):
                continue
            if any(pattern.search(line) for pattern in patterns):
                hits.append(f"HIT: {path}:{lineno}: {line.strip()[:120]}")
    message = (
        "drift: no identity-statement patterns in canonical (non-audit) governance/CONTEXT"
        if not hits
        else f"drift: {len(hits)} identity-statement patterns in canonical files (redefine-id risk)"
    )
    return _result("drift", not hits, message, hits)


def check_amendments(workspace: Path) -> CheckResult:
    ok = (workspace / "GOVERNANCE" / "AMENDMENTS.md").is_file()
    return _result(
        "amendments",
        ok,
        f"amendments: GOVERNANCE/AMENDMENTS.md {'exists (Article X)' if ok else 'missing (Article X)'}",
    )


def check_release_policy(workspace: Path) -> CheckResult:
    ok = (workspace / "GOVERNANCE" / "RELEASE-POLICY.md").is_file()
    return _result(
        "release-policy",
        ok,
        f"release-policy: GOVERNANCE/RELEASE-POLICY.md {'exists' if ok else 'missing'}",
    )


def check_governance_references(workspace: Path) -> CheckResult:
    governance = workspace / "GOVERNANCE"
    audit = governance / "IDENTITY-AUTHORITY-MAP.md"
    extensions = (".md", ".json", ".sh", ".py", ".ts", ".js", ".yaml", ".yml", ".txt", "/")
    historical = {
        "AGENT-REGISTRY.md",
        "CONVENTIONS.md",
        "executive-summary.md",
        "hermes-bootstrap.md",
        "user-operating-profile.md",
        "high-leverage-assets.md",
        "workspace-index.json",
    }
    missing, checked = [], set()
    for doc in sorted(governance.glob("*.md")):
        if doc == audit:
            continue
        fenced = False
        for line in doc.read_text(errors="replace").splitlines():
            if line.lstrip().startswith("```"):
                fenced = not fenced
                continue
            if fenced or line.startswith("    "):
                continue
            for match in re.finditer(
                r"`(" + re.escape(_OPERATOR_HOME_PREFIX) + r"projects/[^`]+)`", line
            ):
                value = match.group(1).rstrip(".,;:")
                if (
                    value in checked
                    or not value.endswith(extensions)
                    or any(c in value for c in "*?[$<>{}")
                ):
                    continue
                checked.add(value)
                if not Path(value).exists() and Path(value).name not in historical:
                    missing.append(value)
    message = (
        "governance: every load-bearing path reference in non-audit docs resolves"
        if not missing
        else f"governance: {len(missing)} load-bearing path references do not resolve"
    )
    return _result(
        "governance-references", not missing, message, (f"MISSING: {p}" for p in missing)
    )


def check_git_identity_overrides(workspace: Path) -> CheckResult:
    # WP-08/R13 scope: scan only inside the workspace (skills/scripts/etc. of this workspace).
    # Scanning the operator's ~/.hermes/ makes the result nondeterministic w.r.t. workspace choice
    # (false FAILs on ad-hoc fixtures) — preserve that as a separate audit task, not a validator invariant.
    roots = [workspace / "INSTRUCTIONS", workspace / "bin", workspace / "scripts"]
    extensions = {
        ".md",
        ".sh",
        ".bash",
        ".py",
        ".js",
        ".ts",
        ".mjs",
        ".cjs",
        ".rb",
        ".yaml",
        ".yml",
        ".json",
        ".toml",
        ".txt",
        ".prompt",
        ".tmpl",
        "",
    }
    patterns = [
        (re.compile(r"git\s+-c\s+user\.name\b"), "git -c user.name"),
        (re.compile(r"git\s+-c\s+user\.email\b"), "git -c user.email"),
        (re.compile(r"\bgit\s+config\s+user\.name\b"), "git config user.name"),
        (re.compile(r"\bgit\s+config\s+user\.email\b"), "git config user.email"),
        (re.compile(r"\bGIT_AUTHOR_NAME\b"), "GIT_AUTHOR_NAME"),
        (re.compile(r"\bGIT_AUTHOR_EMAIL\b"), "GIT_AUTHOR_EMAIL"),
        (re.compile(r"\bGIT_COMMITTER_NAME\b"), "GIT_COMMITTER_NAME"),
        (re.compile(r"\bGIT_COMMITTER_EMAIL\b"), "GIT_COMMITTER_EMAIL"),
    ]
    hits = []
    for root in roots:
        for path in _walk(root) if root.exists() else ():
            if (
                not path.is_file()
                or path.suffix.lower() not in extensions
                or path.name == "validate-workspace.sh"
            ):
                continue
            try:
                lines = path.read_text(errors="replace").splitlines()
            except OSError:
                continue
            fenced = False
            for lineno, line in enumerate(lines, 1):
                stripped = line.lstrip()
                if stripped.startswith(("```", "~~~")):
                    fenced = not fenced
                    continue
                if (
                    fenced
                    or line.startswith(("    ", "\t"))
                    or stripped.startswith("echo ")
                    or " echo " in f" {stripped}"
                ):
                    continue
                for pattern, label in patterns:
                    match = pattern.search(line)
                    if match and not (match.start() > 0 and line[match.start() - 1] == "`"):
                        hits.append(f"HIT: {path}:{lineno}: [{label}] {stripped[:120]}")
                        break
    message = (
        "git-identity: no override patterns in reusable automation artifacts (Article XI)"
        if not hits
        else f"git-identity: {len(hits)} override-pattern hits in reusable automation artifacts (Article XI violation)"
    )
    return _result("git-identity", not hits, message, hits)


def check_project_state_root(workspace: Path) -> CheckResult:
    canonical = (workspace / ".project-state").resolve()
    stray = []
    for path in _walk(workspace):
        if not path.is_dir():
            continue
        # Skip standalone product boundaries (e.g. founderos-core) and
        # everything below them — they have their own .project-state by
        # design, not a stray to be flagged.
        if is_in_product_boundary(path, workspace):
            continue
        try:
            resolved = path.resolve()
        except OSError:
            continue
        if resolved == canonical or canonical in resolved.parents:
            continue
        if path.name in (".project-state", "project-state"):
            stray.append(str(path))
    typo = Path.home() / ".project-state"
    if typo.is_dir():
        stray.append(f"{typo}  [historical typo; canonical root is {canonical}]")
    message = (
        f"project-state-root: only canonical root {canonical}/ exists"
        if not stray
        else f"project-state-root: {len(stray)} stray .project-state directory(ies) outside canonical root"
    )
    return _result("project-state-root", not stray, message, (f"STRAY: {p}" for p in stray))


def check_mission_state_integrity(workspace: Path) -> list[CheckResult]:
    root = workspace / ".project-state"
    failures = []
    if root.is_dir():
        for mission in sorted(path for path in root.iterdir() if path.is_dir()):
            for required in ("source-task.md", "progress.md"):
                if not (mission / required).is_file():
                    failures.append(
                        _result(
                            "mission-state-integrity",
                            False,
                            f"mission-state-integrity: {mission} missing {required}",
                        )
                    )
            source = mission / "source-task.md"
            if source.is_file() and source.stat().st_size == 0:
                failures.append(
                    _result(
                        "mission-state-integrity",
                        False,
                        f"mission-state-integrity: {source} is empty (no intent declared)",
                    )
                )
            if source.is_file() and "RECORD OF RECONSTRUCTION" in source.read_text(
                errors="replace"
            ):
                decisions = mission / "decisions.md"
                if not decisions.is_file() or "Reconstruction rationale" not in decisions.read_text(
                    errors="replace"
                ):
                    failures.append(
                        _result(
                            "mission-state-integrity",
                            False,
                            f"mission-state-integrity: {mission} has RECORD OF RECONSTRUCTION but no Reconstruction rationale in decisions.md",
                        )
                    )
    return failures or [
        _result(
            "mission-state-integrity",
            True,
            "mission-state-integrity: all sprint dirs have required structural artifacts",
        )
    ]


# ── Operator-name typo guard (mission taras-typo-purge-2026-09-05) ────────
# Historical context: LLM MiniMax-M3 regenerates `/home/tasar` (typo of
# `/home/taras`) as a free hallucination when constructing filesystem paths.
# The 2026-08-01 RCA (`.project-state/tasar-rca-2026-08-01/REPORT.md`)
# proved this is endemic; prior grep-and-replace cleanups could not keep
# pace with regeneration. This check is a structural safeguard: any
# workspace file outside the documented allowlist MUST NOT contain a typo
# pattern of the operator name.
#
# Patterns scanned (boundary-anchored to avoid false positives in code
# identifiers and Turkish locale data):
#   - `/home/tasar`, `/home/taros`, `/home/toras` (path-level typo)
#   - bare word `tasar` / `taros` / `toras` in markdown bodies
#
# Allowlist (documented in `.project-state/taras-typo-purge-2026-09-05/
# decisions.md` §D1-D5) — files where the typo is the SUBJECT of the
# document (canonical bug-class spec, lessons, decisions, archive) or
# mission IDs whose slug IS the typo they document.
_OPERATOR_NAME_TYPO_PATTERNS: tuple[str, ...] = (
    r"/home/tasar",
    r"/home/taros",
    r"/home/toras",
)
_OPERATOR_NAME_TYPO_RE = re.compile("|".join(_OPERATOR_NAME_TYPO_PATTERNS))
_OPERATOR_NAME_TYPO_ALLOWLIST: tuple[str, ...] = (
    # All `.project-state/` mission directories: every historical mission
    # that touched the canonical-references / operator-home-typo has
    # legitimate references to `tasar`/`taros`/`toras` in its reports,
    # RCA, and decision records. A new mission directory is exempt by
    # virtue of being a `taras-` / `taras-rca-` mission OR by documenting
    # the typo in its source-task.md / REPORT.md / decisions.md.
    "/.project-state/",
    # All `.audit/` historical audit snapshots: these are frozen audit
    # reports whose content is itself part of the audit trail.
    "/.audit/",
    # Canonical bug-class spec — defines `tasar` as the invalid string class.
    "/GOVERNANCE/canonical-references.yaml",
    # Canonical path-gate detector and its tests (allowlisted by the gate
    # itself; do not duplicate the allowlist here without also updating
    # hermes-agent canonical_path_gate.INTENTIONAL_FIXTURE_PATTERNS).
    "/scripts/canonical_path_gate.py",
    "/tests/scripts/test_canonical_path_gate.py",
    "/knowledge-os/knowledge-os-cli/src/knowledge_os/lint/checks/c12_canonical_references.py",
    "/knowledge-os/knowledge-os-cli/tests/lint/test_c12_canonical_references.py",
    "/knowledge-os/knowledge-os-cli/tests/lint/test_c09_lint_aggregator.py",
    "/knowledge-os/knowledge-os-cli/tests/build/test_workspace_runtime.py",
    # Lessons and decision records documenting the typo as a known class.
    "/knowledge-os/lessons/canonical-path-hallucination",
    "/workspace-knowledge-vault/decisions/",
    # Reports utility scripts (allowlisted in canonical_path_gate).
    "/reports/scan_tasar_occurrences.py",
    "/reports/regression_path_audit.py",
    # Superseded AI Context v3.0 archive (replaced by v3.1).
    "/ARCHIVE/ai-context/v3.0/",
    # CRIS LTS closure archive (frozen historical artifacts).
    "/ARCHIVE/cris-v1-lts-closure-2026-08-01/",
    # Workspace historical reports.
    "/ARCHIVE/workspace-evolution-report.md",
    "/ARCHIVE/workspace-governance-report.md",
    # Constitutional amendment records (FM-001/FM-002 history).
    "/GOVERNANCE/AMENDMENTS.md",
    # Process doc that describes the recurring problem (R2 row).
    "/03-process/2026-08-30-workspace-os-autonomy-plan.md",
    # Blocker index (B2 entry is the historical RESOLVED record).
    "/BLOCKERS-INDEX.md",
    # Workspace index (registry references the mission slug).
    "/CONTEXT/workspace-index.json",
    # SA learning manual docs referencing historical cheatsheet path.
    "/learn/sa-learning-manual/",
    # Raw meeting transcript (historical data, not generated docs).
    "/07-meetings/2026-08-24-discovery/_transcript-raw-",
)


def check_operator_name_spelling(workspace: Path) -> CheckResult:
    """Reject any file outside the allowlist that contains a typo of the
    operator name (`taras`) in path form. This is a structural safeguard
    for the endemic LLM typo documented in the 2026-08-01 RCA.

    Performance: scans only `.md`/`.txt`/`.json`/`.yaml`/`.yml` files (the
    patterns where typos live); limits to first 8 KiB per file (typos appear
    in headers/imports, not in the middle of large content bodies); skips
    `_walk` directories that are guaranteed not to contain user-facing typos
    (binaries, caches, node_modules, build output).
    """
    violations: list[str] = []
    scanned = 0
    suffixes = {".md", ".txt", ".json", ".yaml", ".yml"}
    # `_walk` already filters by SKIP_DIRS at the directory level; we
    # additionally reject individual files by suffix here.
    skip_suffixes = {
        ".pyc",
        ".so",
        ".o",
        ".a",
        ".lib",
        ".dll",
        ".dylib",
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".ico",
        ".pdf",
        ".zip",
        ".tar",
        ".gz",
        ".bz2",
        ".xz",
        ".7z",
        ".rar",
        ".mp3",
        ".mp4",
        ".mov",
        ".wav",
        ".flac",
        ".ogg",
        ".woff",
        ".woff2",
        ".ttf",
        ".otf",
        ".eot",
        ".min.js",
        ".min.css",
        ".js.map",
        ".css.map",
        ".lock",
        ".sum",
    }
    head_bytes = 8192
    try:
        for path in _walk(workspace):
            if not path.is_file():
                continue
            # Skip standalone product boundaries (e.g. founderos-core):
            # they own their own filesystem and the wsos typo guard
            # doesn't apply to their content.
            if is_in_product_boundary(path, workspace):
                continue
            # Per-file extension allow/deny.
            if path.suffix not in suffixes:
                continue
            if path.suffix in skip_suffixes:
                continue
            # Cheap fast-path: stat only; do not read unless cheap signal
            # suggests we should. We need to read at least head_bytes, so
            # there's no way to avoid the I/O — but we keep it bounded.
            try:
                with path.open("rb") as fh:
                    raw = fh.read(head_bytes)
            except OSError:
                continue
            # Quick negative-check: if no path-shape typo byte is in the
            # first head_bytes, skip. Otherwise scan in full.
            if not any(token in raw for token in (b"/home/tasar", b"/home/taros", b"/home/toras")):
                scanned += 1
                continue
            try:
                text = raw.decode("utf-8", errors="replace")
            except UnicodeDecodeError:
                continue
            scanned += 1
            rel = str(path)
            if any(fragment in rel for fragment in _OPERATOR_NAME_TYPO_ALLOWLIST):
                continue
            for line_no, line in enumerate(text.splitlines(), start=1):
                if _OPERATOR_NAME_TYPO_RE.search(line):
                    snippet = line.strip()[:120]
                    violations.append(f"{path.relative_to(workspace)}:{line_no}: {snippet}")
                    break  # one finding per file is enough; detail is the snippet
    except Exception as exc:  # one failed check must not suppress the report
        return _result(
            "operator-name-spelling",
            False,
            f"operator-name-spelling: environment error: {exc}",
        )
    ok = not violations
    message = (
        f"operator-name-spelling: scanned {scanned} files; no forbidden "
        f"operator-name typo patterns detected"
        if ok
        else f"operator-name-spelling: {len(violations)} file(s) contain a "
        f"typo of operator name (tasar/taros/toras). See canonical-references.yaml "
        f"for the documented bug class; add to allowlist only with justification "
        f"in .project-state/taras-typo-purge-2026-09-05/decisions.md"
    )
    return _result("operator-name-spelling", ok, message, violations)


INVARIANTS: tuple[Check, ...] = (
    check_path_integrity,
    check_bootstrap_coherence,
    check_authority_uniqueness,
    check_symlink_integrity,
    check_identity_drift,
    check_amendments,
    check_release_policy,
    check_governance_references,
    check_git_identity_overrides,
    check_project_state_root,
    check_mission_state_integrity,
    check_operator_name_spelling,
)
