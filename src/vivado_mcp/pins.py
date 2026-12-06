"""Package pin -> I/O bank / board I/O standard (for writing .xdc files without Tcl).

* Banks come from the device: a one-time ``vivado -mode batch`` run (``link_design -part``,
  ~12 s, no project involved) dumps every package pin of a part into a cache file
  ``~/.vivado_mcp/parts/<part>.tsv``. Later lookups are instant.
* The I/O standard the board vendor uses for a pin comes from the board files
  (``part0_pins.xml``: name, loc, iostandard), which also give the bank voltage the board
  files assume.
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

CACHE_DIR = Path.home() / ".vivado_mcp" / "parts"
CREATE_NO_WINDOW = 0x08000000

_PART = re.compile(r"^[a-z0-9][a-z0-9\-]{5,40}$", re.I)
_BANK_TYPES = {
    "BT_HIGH_RANGE": "HR (1.2-3.3 V)",
    "BT_HIGH_PERFORMANCE": "HP (1.0-1.8 V)",
    "BT_HIGH_DENSITY": "HD (1.2-3.3 V)",
    "BT_MGT": "transceiver",
}
_VOLTS = {
    "LVCMOS33": 3.3, "LVTTL": 3.3, "LVCMOS25": 2.5, "LVCMOS18": 1.8, "LVCMOS15": 1.5,
    "LVCMOS12": 1.2, "SSTL15": 1.5, "DIFF_SSTL15": 1.5, "SSTL135": 1.35, "SSTL18_I": 1.8,
    "SSTL18_II": 1.8, "HSTL_I_18": 1.8, "LVDS_25": 2.5, "TMDS_33": 3.3,
}  # fmt: skip

_DUMP_TCL = r"""
link_design -part {PART}
set f [open {OUT} w]
foreach pp [get_package_pins] {
    set bt {}
    catch {set bt [get_property BANK_TYPE [get_iobanks -of $pp]]}
    puts $f "[get_property NAME $pp]\t[get_property BANK $pp]\t$bt\t[get_property PIN_FUNC $pp]"
}
close $f
"""


class PinError(ValueError):
    pass


def part_pins(part: str, vivado_path: str | None) -> dict[str, dict[str, str]]:
    """{pin: {bank, bank_type, function}} for a part (cached; first call runs Vivado batch)."""
    part = part.strip().lower()
    if not _PART.match(part):
        raise PinError(f"not a part name: {part!r} (e.g. xc7z020clg484-1)")
    cache = CACHE_DIR / f"{part}.tsv"
    if not cache.is_file():
        if not vivado_path or not os.path.isfile(vivado_path):
            raise PinError("Vivado not found (start_session first) to read the part's pins")
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="vmcp_pins_") as tmp:
            out = Path(tmp) / "pins.tsv"
            script = Path(tmp) / "dump.tcl"
            script.write_text(
                _DUMP_TCL.replace("{PART}", part).replace("{OUT}", "{" + out.as_posix() + "}"),
                encoding="utf-8",
            )
            cmd = [vivado_path, "-mode", "batch", "-nojournal", "-nolog", "-source", str(script)]
            if os.name == "nt":
                cmd = ["cmd", "/d", "/c", "call", *cmd]
            run = subprocess.run(
                cmd, cwd=tmp, capture_output=True, text=True, errors="replace", timeout=300,
                stdin=subprocess.DEVNULL, creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
            )  # fmt: skip
            if not out.is_file() or out.stat().st_size == 0:
                errs = [x for x in run.stdout.splitlines() if x.startswith("ERROR")]
                raise PinError(f"Vivado could not list the pins of {part}: {errs[:3] or run.stdout[-500:]}")
            cache.write_text(out.read_text(encoding="utf-8"), encoding="utf-8")
    pins: dict[str, dict[str, str]] = {}
    for line in cache.read_text(encoding="utf-8").splitlines():
        cols = line.split("\t")
        if len(cols) >= 4:
            pins[cols[0].upper()] = {"bank": cols[1], "bank_type": cols[2], "function": cols[3]}
    return pins


def board_pins_file(board_part: str) -> Path | None:
    """part0_pins.xml of a board part like avnet.com:zedboard:part0:1.4 (board store / install)."""
    fields = board_part.split(":")
    if len(fields) < 4:
        return None
    board, version = fields[1], fields[3]
    roots = []
    if os.environ.get("APPDATA"):
        roots.append(Path(os.environ["APPDATA"]) / "Xilinx" / "Vivado")
    roots.append(Path.home() / ".Xilinx" / "Vivado")
    for base in ("C:/AMDDesignTools", "C:/Xilinx", "/tools/Xilinx", "/opt/Xilinx"):
        if Path(base).is_dir():
            roots += [p / "data" for p in Path(base).glob("20*")]
            roots += [p / "Vivado" / "data" for p in Path(base).glob("20*")]
    hits: list[Path] = []
    for root in roots:
        if root.is_dir():
            hits += [p for p in root.glob(f"**/{board}/**/part0_pins.xml")]
    hits = [h for h in hits if version in h.parts] or hits
    return sorted(hits, key=lambda h: str(h))[-1] if hits else None


def board_pins(board_part: str) -> dict[str, dict[str, str]]:
    """{LOC: {name, iostandard}} from the board files ({} without board files)."""
    f = board_pins_file(board_part) if board_part else None
    if f is None:
        return {}
    out: dict[str, dict[str, str]] = {}
    for el in ET.parse(f).getroot().iter("pin"):
        loc = (el.get("loc") or "").upper()
        if loc:
            out[loc] = {"name": el.get("name", ""), "iostandard": el.get("iostandard", "")}
    return out


def pin_info(names: list[str], part: str, board_part: str, vivado_path: str | None) -> dict:
    """Bank, bank type and board I/O standard for package pins, board pin names or a whole
    board interface (e.g. "sws_8bits")."""
    if not names:
        raise PinError('give pins, e.g. ["F22", "T22"], board pin names or an interface ("sws_8bits")')
    dev = part_pins(part, vivado_path)
    board = board_pins(board_part)
    by_name = {v["name"].lower(): loc for loc, v in board.items()}
    locs: list[str] = []
    unknown: list[str] = []
    for n in names:
        key = n.strip()
        if key.upper() in dev:
            locs.append(key.upper())
        elif key.lower() in by_name:
            locs.append(by_name[key.lower()])
        elif matches := [loc for name, loc in sorted(by_name.items()) if name.startswith(key.lower() + "_")]:
            locs += matches  # a board interface: all its pins
        else:
            unknown.append(key)
    rows, banks = [], {}
    for loc in dict.fromkeys(locs):
        d = dev[loc]
        b = board.get(loc, {})
        rows.append({
            "pin": loc, "bank": d["bank"], "bank_type": _BANK_TYPES.get(d["bank_type"], d["bank_type"]),
            "function": d["function"], "board_name": b.get("name"), "board_iostandard": b.get("iostandard"),
        })  # fmt: skip
        banks.setdefault(d["bank"], None)
    bank_info = {}
    for bank in banks:
        stds = sorted({v["iostandard"] for loc, v in board.items()
                       if dev.get(loc, {}).get("bank") == bank and v["iostandard"]})  # fmt: skip
        volts = sorted({_VOLTS[s] for s in stds if s in _VOLTS})
        bank_info[bank] = {
            "board_iostandards": stds,
            "voltage_v": volts[0] if len(volts) == 1 else (volts or None),
        }
    out: dict[str, object] = {"part": part, "board_part": board_part or None, "pins": rows,
                              "banks": bank_info}  # fmt: skip
    if unknown:
        out["unknown"] = unknown
    if board:
        out["note"] = (
            "board_iostandard / voltage_v are what the board files use. All pins of one bank share "
            "its voltage, so use a matching IOSTANDARD for every pin in that bank. A board with an "
            "adjustable bank voltage (jumper) may be set differently: check its user guide."
        )
    else:
        out["note"] = "No board files for this project: bank voltages come from the board's schematic/guide."
    return out
