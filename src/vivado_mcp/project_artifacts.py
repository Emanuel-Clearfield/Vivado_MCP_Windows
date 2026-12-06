"""Safe discovery and reading of Vivado project artifacts."""

from __future__ import annotations

import fnmatch
import re
from pathlib import Path

_DEFAULT_DIRECTORIES = (".runs", ".sim", ".Xil")
_DEFAULT_MAX_BYTES = 2 * 1024 * 1024


def project_root(path: str | Path) -> Path:
    """Return a resolved project directory, rejecting non-directories."""
    root = Path(path).expanduser().resolve()
    if not root.is_dir():
        raise ValueError(f"Project directory does not exist: {root}")
    return root


def _is_artifact_path(root: Path, path: Path) -> bool:
    relative = path.relative_to(root)
    return any(
        part.endswith(_DEFAULT_DIRECTORIES)
        or part in _DEFAULT_DIRECTORIES
        or ".runs" in part
        or ".sim" in part
        for part in relative.parts
    )


def list_artifacts(
    path: str | Path,
    pattern: str = "*",
    limit: int = 200,
) -> list[dict[str, object]]:
    """List files under a project, including sibling-style Vivado directories."""
    if limit < 1:
        raise ValueError("limit must be at least 1")
    root = project_root(path)
    entries: list[dict[str, object]] = []
    for candidate in sorted(root.rglob("*")):
        if not candidate.is_file() or not fnmatch.fnmatch(candidate.name, pattern):
            continue
        if not _is_artifact_path(root, candidate) and candidate.suffix.lower() not in {
            ".log",
            ".jou",
            ".rpt",
            ".vcd",
            ".wdb",
        }:
            continue
        entries.append(
            {
                "path": str(candidate.relative_to(root)),
                "size_bytes": candidate.stat().st_size,
            }
        )
        if len(entries) >= limit:
            break
    return entries


def read_artifact(
    root_path: str | Path,
    artifact_path: str,
    max_bytes: int = _DEFAULT_MAX_BYTES,
    tail_lines: int | None = None,
) -> dict[str, object]:
    """Read a bounded artifact path beneath the project root."""
    if max_bytes < 1:
        raise ValueError("max_bytes must be at least 1")
    root = project_root(root_path)
    candidate = (root / artifact_path).resolve()
    if candidate != root and root not in candidate.parents:
        raise ValueError("Artifact path must remain inside the project directory")
    if not candidate.is_file():
        raise FileNotFoundError(f"Artifact does not exist: {artifact_path}")

    data = candidate.read_bytes()
    truncated = len(data) > max_bytes
    if truncated:
        data = data[-max_bytes:]
    text = data.decode("utf-8", errors="replace")
    if tail_lines is not None:
        if tail_lines < 1:
            raise ValueError("tail_lines must be at least 1")
        text = "\n".join(text.splitlines()[-tail_lines:])
    return {
        "path": str(candidate.relative_to(root)),
        "content": text,
        "size_bytes": candidate.stat().st_size,
        "truncated": truncated,
    }


def parse_simulation_result(root_path: str | Path) -> dict[str, object]:
    """Summarize the newest simulation run of a project.

    Only the logs of the newest simulation folder (``<proj>.sim/<fileset>/<mode>/xsim``) are
    read, never synthesis/implementation logs. PASS/FAIL markers come from the simulator
    output (``simulate.log``, which holds the testbench's $display lines); errors are lines
    that START with ERROR/Error/FATAL/Fatal (compile, elaborate or runtime), so summary lines
    like "0 Errors encountered" do not count.
    """
    root = project_root(root_path)
    logs = [root / str(e["path"]) for e in list_artifacts(root, pattern="*.log", limit=2000)]
    sim_logs = [p for p in logs if any(".sim" in part for part in p.relative_to(root).parts)]
    if not sim_logs:
        return {"status": "unknown", "pass_markers": 0, "fail_markers": 0, "errors": [],
                "warnings": [], "output": [], "log_path": None,
                "note": "No simulation logs found (run_simulation has not run yet)."}  # fmt: skip
    newest = max(sim_logs, key=lambda p: p.stat().st_mtime)
    sim_dir = newest.parent
    in_dir = [p for p in sim_logs if p.parent == sim_dir]
    simulate = sim_dir / "simulate.log"
    marker_logs = [simulate] if simulate in in_dir else in_dir

    pass_count = fail_count = 0
    errors: list[str] = []
    warnings: list[str] = []
    output: list[str] = []
    for log in sorted(in_dir, key=lambda p: p.stat().st_mtime):
        lines = log.read_text(encoding="utf-8", errors="replace").splitlines()
        for line in lines:
            s = line.strip()
            if _ERROR_LINE.match(s):
                errors.append(s)
            elif s.startswith("WARNING:"):
                warnings.append(s)
        if log in marker_logs:
            for line in lines:
                if line.startswith(("INFO:", "WARNING:", "#", "source ", "Time resolution")):
                    continue
                pass_count += len(_PASS_WORD.findall(line))
                fail_count += len(_FAIL_WORD.findall(line))
            output.extend(lines)

    status = "failed" if fail_count or errors else "passed" if pass_count else "unknown"
    result: dict[str, object] = {
        "status": status,
        "pass_markers": pass_count,
        "fail_markers": fail_count,
        "errors": errors[-20:],
        "warnings": warnings[-20:],
        "output": [line for line in output if line.strip()][-30:],
        "log_path": str((simulate if simulate in in_dir else newest).relative_to(root)),
    }
    if status == "unknown":
        result["note"] = (
            "No PASS/FAIL marker in the simulator output: print e.g. \"TEST PASS\" / "
            "\"TEST FAIL\" with $display in the testbench, or read 'output'."
        )
    return result


_ERROR_LINE = re.compile(r"^(ERROR|Error|FATAL|Fatal)\b\s*:")
_PASS_WORD = re.compile(r"\bPASS(?:ED|ES)?\b", re.IGNORECASE)
_FAIL_WORD = re.compile(r"\bFAIL(?:ED|S|URE|URES)?\b", re.IGNORECASE)
