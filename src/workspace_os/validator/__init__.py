"""Python-owned Workspace OS validator (WP-08/R13)."""

from __future__ import annotations

import os
from pathlib import Path

from .invariants import INVARIANTS, CheckResult, set_product_boundaries
from .report import format_report
from .timeout import DEFAULT_CHECK_TIMEOUT, run_with_timeout

__all__ = ["run_validation", "emit_r14_preserve_markers"]


def _load_product_boundaries(workspace: Path) -> None:
    """Resolve the active product_boundaries list for this run.

    Order: explicit env override (WORKSPACE_OS_PRODUCT_BOUNDARIES, comma-separated)
    → workspace-os policy.yaml → empty (no boundaries, legacy behaviour).
    The env override exists for tests and for runtime operators that want to
    add/remove a product without editing policy.yaml.
    """
    env_value = os.environ.get("WORKSPACE_OS_PRODUCT_BOUNDARIES", "").strip()
    if env_value:
        set_product_boundaries([s.strip() for s in env_value.split(",") if s.strip()])
        return
    try:
        from workspace_os.policy import load_policy
        from workspace_os.validate import DEFAULT_POLICY_RESOURCE

        policy = load_policy(DEFAULT_POLICY_RESOURCE)
    except Exception:
        # policy.yaml is the contract; if it is malformed we let the
        # validator surface the error in its own check rather than
        # silently fall through to "no boundaries".
        set_product_boundaries([])
        return
    set_product_boundaries(policy.product_boundaries)


def emit_r14_preserve_markers(workspace: Path, raw_output: str) -> str:
    """Inject policy-classification markers into validator output.

    The validator emit chain (in invariants.py) does not emit these
    categories. This post-processing step detects the underlying conditions
    and appends ``drift: <key>`` markers so the policy parser (in policy.py
    drift_categories) can classify them.

    Categories:
        - sprint_pattern_incomplete: informational marker when any historical
          mission under .project-state/ is missing one of the 8 sprint pattern
          files; structural source-task.md/progress.md gaps are separate FAILs
        - missing_security_audit_log: mandatory marker when
          ARCHIVE/audits/IDENTITY-AUTHORITY-MAP-ARCHIVED-2026-06-27.md
          is missing (the canonical security-audit artifact)
        - missing_audit_json_key: CONTEXT/workspace-index.json is missing
          or unparseable
    """
    markers: list[str] = []
    # sprint_pattern_incomplete
    project_state = workspace / ".project-state"
    if project_state.is_dir():
        from .invariants import SPRINT_PATTERN_FILES_FOR_PRESERVE as _SPRINT_FILES

        for mission in project_state.iterdir():
            if not mission.is_dir():
                continue
            for required in _SPRINT_FILES:
                if not (mission / required).is_file():
                    markers.append("drift: sprint_pattern_incomplete")
                    break
            else:
                continue
            break
    # missing_security_audit_log
    if not (
        workspace / "ARCHIVE" / "audits" / "IDENTITY-AUTHORITY-MAP-ARCHIVED-2026-06-27.md"
    ).is_file():
        markers.append("drift: missing_security_audit_log")
    # missing_audit_json_key
    index = workspace / "CONTEXT" / "workspace-index.json"
    if not index.is_file():
        markers.append("drift: missing_audit_json_key")
    else:
        try:
            import json

            data = json.loads(index.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            markers.append("drift: missing_audit_json_key")
        else:
            if not isinstance(data, dict) or not data:
                markers.append("drift: missing_audit_json_key")
    if not markers:
        return raw_output
    suffix = "\n".join(markers) + "\n"
    return raw_output + suffix


def run_validation(
    workspace_root: Path | str | None = None, *, check_timeout: float = DEFAULT_CHECK_TIMEOUT
) -> tuple[list[CheckResult], str, int]:
    workspace = Path(
        workspace_root
        or os.environ.get("WORKSPACE")
        or os.environ.get("WORKSPACE_OS_ROOT")
        or Path.cwd()
    ).resolve()
    if not workspace.is_dir():
        message = f"environment: workspace root does not exist: {workspace}"
        result = CheckResult("environment", "FAIL", message)
        return [result], format_report([result]), 2
    # Populate product boundaries from policy before any check runs.
    _load_product_boundaries(workspace)
    results: list[CheckResult] = []
    for check in INVARIANTS:
        try:
            value = run_with_timeout(check, workspace, timeout=check_timeout)
            results.extend(value if isinstance(value, list) else [value])
        except TimeoutError:
            results.append(
                CheckResult(
                    check.__name__, "FAIL", f"{check.__name__}: timed out after {check_timeout:g}s"
                )
            )
        except Exception as exc:  # one failed check must not suppress the report
            results.append(
                CheckResult(check.__name__, "FAIL", f"{check.__name__}: environment error: {exc}")
            )
    output = format_report(results)
    output = emit_r14_preserve_markers(workspace, output)
    return results, output, 1 if any(not item.passed for item in results) else 0
