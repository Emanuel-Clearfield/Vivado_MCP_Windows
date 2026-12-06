"""Short summaries of the report files Vivado's runs already write (no open_run needed).

An implementation run (impl_1) leaves <top>_utilization_placed.rpt, _timing_summary_routed.rpt,
_power_routed.rpt and _drc_routed.rpt in its run directory; synthesis leaves
<top>_utilization_synth.rpt. Reading them is instant, while open_run + report_* loads the
whole design (tens of seconds, a lot of memory). Formats checked against Vivado 2025.2.
"""

from __future__ import annotations

import re
from pathlib import Path

KINDS = ("summary", "utilization", "timing", "power", "drc")

# kind -> report file suffixes, best first (implementation, then synthesis)
_FILES = {
    "utilization": ("_utilization_placed.rpt", "_utilization_synth.rpt"),
    "timing": ("_timing_summary_routed.rpt", "_timing_summary_postroute_physopted.rpt"),
    "power": ("_power_routed.rpt",),
    "drc": ("_drc_routed.rpt", "_drc_opted.rpt"),
}

# Resources a person looks at first; listed before the rest, in this order.
_KEY_RESOURCES = ("Slice LUTs", "Slice Registers", "Slice", "Block RAM Tile", "DSPs",
                  "Bonded IOB", "BUFGCTRL", "MMCME2_ADV", "PLLE2_ADV")  # fmt: skip

_TIMING_NAMES = ("wns_ns", "tns_ns", "setup_failing_endpoints", "setup_total_endpoints",
                 "whs_ns", "ths_ns", "hold_failing_endpoints", "hold_total_endpoints",
                 "wpws_ns", "tpws_ns", "pulse_width_failing_endpoints",
                 "pulse_width_total_endpoints")  # fmt: skip

_ROW = re.compile(r"^\|(.*)\|\s*$")


class ReportError(ValueError):
    pass


def find_report(run_dirs: list[str], kind: str) -> Path | None:
    """Newest matching report of `kind` in the run directories (impl first)."""
    for suffix in _FILES[kind]:
        for d in run_dirs:
            hits = [p for p in Path(d).glob(f"*{suffix}") if "methodology" not in p.name]
            if hits:
                return max(hits, key=lambda p: p.stat().st_mtime)
    return None


def _cells(line: str) -> list[str] | None:
    m = _ROW.match(line.rstrip())
    return [c.strip() for c in m.group(1).split("|")] if m else None


def _num(text: str) -> float | None:
    try:
        return float(text.replace("<", "").strip())
    except ValueError:
        return None


def utilization(text: str) -> list[dict[str, object]]:
    """Rows of the "Site Type | Used | ... | Available | Util%" tables with used > 0,
    key resources (LUTs, registers, BRAM, DSP, IOB, clocks) first."""
    rows: dict[str, dict[str, object]] = {}
    header: list[str] | None = None
    for line in text.splitlines():
        cells = _cells(line)
        if cells is None:
            if not line.startswith("+"):
                header = None  # a table ends at the first line that is neither row nor border
            continue
        if "Used" in cells and "Site Type" in cells:
            header = cells
            continue
        if header is None or "Available" not in header:
            continue
        raw = line.split("|")[1]
        if raw.startswith("   "):
            continue  # indented sub-row (LUT as Logic under Slice LUTs)
        row = dict(zip(header, cells, strict=False))
        name, used = str(row.get("Site Type", "")).rstrip("*"), _num(str(row.get("Used", "")))
        if not name or used is None or used == 0 or name in rows:
            continue
        rows[name] = {"resource": name, "used": int(used), "available": row.get("Available", ""),
                      "util_percent": row.get("Util%", "")}  # fmt: skip
    key = [rows.pop(k) for k in _KEY_RESOURCES if k in rows]
    return key + list(rows.values())


def timing(text: str) -> dict[str, object]:
    """Design Timing Summary (WNS/TNS/WHS/...), the verdict line and the clocks."""
    lines = text.splitlines()
    out: dict[str, object] = {}
    for i, line in enumerate(lines):
        if "Design Timing Summary" not in line:
            continue
        # header "WNS(ns) TNS(ns) ...", a dash line, then the 12 values
        for j in range(i, min(i + 12, len(lines) - 2)):
            if lines[j].lstrip().startswith("WNS(ns)"):
                values = lines[j + 2].split()
                if len(values) == len(_TIMING_NAMES):
                    out.update(zip(_TIMING_NAMES, values, strict=True))
                break
        break
    for line in lines:
        s = line.strip()
        if s.startswith(("All user specified timing constraints are met",
                         "Timing constraints are not met",
                         "There are no user specified timing constraints")):  # fmt: skip
            out["verdict"] = s
            break
    clocks = []
    for i, line in enumerate(lines):
        if not line.startswith("| Clock Summary"):
            continue
        for row in lines[i + 1:i + 60]:
            parts = row.split()
            # "clk_fpga_0  {0.000 5.000}  10.000  100.000"
            if len(parts) >= 4 and "{" in row and _num(parts[-1]) is not None:
                clocks.append({"clock": parts[0], "period_ns": parts[-2], "mhz": parts[-1]})
            elif clocks and not row.strip():
                break
        break
    if clocks:
        out["clocks"] = clocks
    if not out:
        raise ReportError("not a timing summary report")
    return out


def power(text: str) -> dict[str, str]:
    lines = text.splitlines()
    hits = [i for i, line in enumerate(lines) if line.strip() == "1. Summary"]
    start = hits[-1] if hits else 0  # the first hit is the table of contents
    table: dict[str, str] = {}
    for line in lines[start:start + 25]:
        cells = _cells(line)
        if cells and len(cells) == 2 and cells[0]:
            table[cells[0]] = cells[1]
    keep = ("Total On-Chip Power (W)", "Dynamic (W)", "Device Static (W)",
            "Junction Temperature (C)", "Max Ambient (C)", "Confidence Level")  # fmt: skip
    return {k: table[k] for k in keep if k in table}


def drc(text: str) -> dict[str, object]:
    rows = []
    header = None
    for line in text.splitlines():
        cells = _cells(line)
        if cells is None:
            continue
        if cells[:2] == ["Rule", "Severity"]:
            header = cells
            continue
        if header and len(cells) == len(header):
            keys = ("rule", "severity", "description", "count")
            rows.append(dict(zip(keys, cells, strict=False)))
    errors = [r for r in rows if r["severity"].lower().startswith(("error", "critical"))]
    return {"checks": rows[:30], "error_rules": len(errors)}


_PARSERS = {"utilization": utilization, "timing": timing, "power": power, "drc": drc}


def build_report(run_dirs: list[str], kind: str = "summary") -> dict[str, object]:
    """Parse the run reports; `summary` = the key numbers of all of them."""
    kind = (kind or "summary").strip().lower()
    if kind not in KINDS:
        raise ReportError(f"kind must be one of {KINDS}")
    wanted = list(_PARSERS) if kind == "summary" else [kind]
    out: dict[str, object] = {}
    files: dict[str, str] = {}
    missing = []
    for k in wanted:
        path = find_report(run_dirs, k)
        if path is None:
            missing.append(k)
            continue
        files[k] = str(path)
        try:
            parsed = _PARSERS[k](path.read_text(encoding="utf-8", errors="replace"))
        except ReportError as exc:
            out[f"{k}_error"] = str(exc)
            continue
        if kind == "summary" and k == "utilization":
            parsed = parsed[:6]  # type: ignore[index]
        out[k] = parsed
    if not files:
        raise ReportError(
            "No report files found: the build has not finished (hardware_build_status) or "
            "the runs were reset."
        )
    out["report_files"] = files  # full text: read_project_artifact
    if missing:
        out["not_available"] = missing
    return out
