"""ARM (Zynq PS) software flow: Vitis builds, XSDB download/run/memory access, UART monitor.

Vitis and XSDB run as separate processes (not inside the Vivado session):

  * Vitis: `vitis -s vitis_runner.py` with the arguments in a JSON file (Vitis 2025.2 Python API;
    classic XSCT `platform create`/`app create` is deprecated). ~15 s start-up per call.
  * XSDB:  `xsdb <script.tcl>` per call. It talks to the same hw_server (localhost:3121) as the
    Vivado Hardware Manager, which may stay open.

Both are slow, so they run as background ProcessJobs: a tool call waits a bounded time and
otherwise returns status "running" + job_id (collected with job_status, like Vivado jobs).

UART: UartMonitor drains the serial port in a background thread into a BOUNDED buffer, collapses
repeated lines and caps what one read returns. A program that prints in a tight loop therefore
cannot stall the board's UART or flood the agent; the agent sees "line repeated N times".
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
import zipfile
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from vivado_mcp.winproc import ProcessTree

LOG_DIR = Path.home() / ".vivado_mcp" / "logs" / "arm"
RUNNER = Path(__file__).with_name("vitis_runner.py")
MAX_LOG_RETURN = 6000  # characters of process output returned to the agent
CREATE_NO_WINDOW = 0x08000000


class ArmFlowError(ValueError):
    pass


# --------------------------------------------------------------------------- tool discovery


def find_tool(name: str, vivado_path: str | None = None) -> str:
    """Locate vitis / xsdb (.bat on Windows): env VITIS_BIN, next to Vivado, or common roots."""
    exe = f"{name}.bat" if os.name == "nt" else name
    candidates = []
    if os.environ.get("VITIS_BIN"):
        candidates.append(Path(os.environ["VITIS_BIN"]) / exe)
    if vivado_path:
        vp = Path(vivado_path)
        # .../<ver>/Vivado/bin/vivado.bat -> .../<ver>/Vitis/bin
        candidates.append(vp.parent.parent.parent / "Vitis" / "bin" / exe)
    for root in ("C:/AMDDesignTools", "C:/Xilinx", "/tools/Xilinx", "/opt/Xilinx"):
        for ver in sorted(Path(root).glob("20*"), reverse=True) if Path(root).is_dir() else []:
            candidates.append(ver / "Vitis" / "bin" / exe)
            candidates.append(Path(root) / "Vitis" / ver.name / "bin" / exe)
    found = shutil.which(exe)
    if found:
        candidates.append(Path(found))
    for c in candidates:
        if c.is_file():
            return str(c)
    raise ArmFlowError(
        f"{exe} not found. Install Vitis (same version as Vivado) or set VITIS_BIN to its bin folder."
    )


def find_gnu(tool: str, vivado_path: str | None = None) -> str:
    """arm-none-eabi-<tool> (nm, addr2line) of the Vitis install (<ver>/gnu/aarch32/...)."""
    exe = f"arm-none-eabi-{tool}" + (".exe" if os.name == "nt" else "")
    candidates = []
    try:
        ver = Path(find_tool("xsdb", vivado_path)).parents[2]  # <ver>/Vitis/bin/xsdb.bat
        for sub in ("gnu", "Vitis/gnu"):
            for host in ("nt", "lin"):
                candidates.append(ver / sub / "aarch32" / host / "gcc-arm-none-eabi" / "bin" / exe)
    except ArmFlowError:
        pass
    found = shutil.which(exe)
    if found:
        candidates.append(Path(found))
    for c in candidates:
        if c.is_file():
            return str(c)
    raise ArmFlowError(f"{exe} not found (it comes with Vitis: <version>/gnu/aarch32/.../bin).")


def _gnu(tool: str, args: list[str], vivado_path: str | None) -> str:
    out = subprocess.run(
        [find_gnu(tool, vivado_path), *args],
        capture_output=True, text=True, errors="replace", timeout=60,
        creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
    )  # fmt: skip
    if out.returncode != 0:
        raise ArmFlowError(f"arm-none-eabi-{tool} failed: {out.stderr.strip()[:300]}")
    return out.stdout


_SYMS: dict[tuple[str, float], dict[str, tuple[int, int]]] = {}


def elf_symbols(elf: Path, vivado_path: str | None = None) -> dict[str, tuple[int, int]]:
    """Functions and variables of an ELF: name -> (address, size in bytes; 0 if unknown)."""
    key = (str(elf), elf.stat().st_mtime)
    if key not in _SYMS:
        syms: dict[str, tuple[int, int]] = {}
        for line in _gnu("nm", ["-S", "--defined-only", str(elf)], vivado_path).splitlines():
            parts = line.split()
            if len(parts) == 4:
                addr, size, kind, name = parts
            elif len(parts) == 3:
                (addr, kind, name), size = parts, "0"
            else:
                continue
            if kind in "bBdDrRtTgGsS" and name not in syms:  # code and data, not debug/abs
                syms[name] = (int(addr, 16), int(size, 16))
        _SYMS.clear()  # one ELF at a time is enough
        _SYMS[key] = syms
    return _SYMS[key]


def symbol_address(elf: Path, name: str, vivado_path: str | None = None) -> tuple[int, int]:
    import difflib  # noqa: PLC0415

    syms = elf_symbols(elf, vivado_path)
    if name in syms:
        return syms[name]
    close = difflib.get_close_matches(name, list(syms), n=5, cutoff=0.6)
    raise ArmFlowError(
        f"No symbol '{name}' in {elf.name}"
        + (f". Close matches: {close}" if close else "")
        + ". Only global and static variables/functions have one (locals live on the stack)."
    )


def symbolize(elf: Path, addrs: list[int], vivado_path: str | None = None) -> list[str]:
    """'0x00101308 main (main.c:42)' per address, from the ELF's debug info."""
    if not addrs:
        return []
    text = _gnu("addr2line", ["-f", "-C", "-e", str(elf)] + [f"0x{a:x}" for a in addrs],
                vivado_path)  # fmt: skip
    lines = text.splitlines()
    out = []
    for i, a in enumerate(addrs):
        func = lines[2 * i].strip() if 2 * i < len(lines) else "??"
        loc = lines[2 * i + 1].strip() if 2 * i + 1 < len(lines) else "??:0"
        file, _, line = loc.rpartition(":")
        line = line.split()[0] if line.strip() else "?"
        if file and file != "??" and line not in ("?", "0"):
            out.append(f"0x{a:08X} {func} ({Path(file).name}:{line})")
        else:  # library code without debug line info
            out.append(f"0x{a:08X} {func}")
    return out


_HEX = re.compile(r"\b(?:0x)?([0-9a-fA-F]{5,8})\b")


def annotate_state(result: dict, elf: Path, vivado_path: str | None = None) -> dict:
    """Add function/file:line to arm_state's pc and backtrace."""
    out = dict(result)
    pc = _HEX.search(str(result.get("pc", "")))
    frames = []
    for frame in str(result.get("backtrace", "")).split("|"):
        m = re.search(r"0x([0-9a-fA-F]+)", frame)
        if m:
            frames.append(int(m.group(1), 16))
    addrs = ([int(pc.group(1), 16)] if pc else []) + frames
    named = symbolize(elf, addrs, vivado_path)
    if pc:
        out["pc_symbol"] = named.pop(0)
        if out["pc_symbol"].endswith(" ??"):
            out["warning"] = (
                f"The pc is not inside {elf.name}: the board probably runs another program. "
                "Pass that program's elf (symbols, and arm_memory(symbol=...), would be wrong)."
            )
    if named:
        out["backtrace_symbols"] = named
    out["elf"] = str(elf)
    return out


def _port_open(host: str, port: int) -> bool:
    import socket  # noqa: PLC0415

    try:
        with socket.create_connection((host, port), timeout=0.5):
            return True
    except OSError:
        return False


def ensure_hw_server(url: str, vivado_path: str | None = None) -> str:
    """Start hw_server ourselves (outside any job) if nothing listens on the url's port.

    Otherwise xsdb launches one INSIDE its job and our cleanup would kill it, cutting off a
    Vivado Hardware Manager that shares it. Returns "running" or "started".
    """
    m = re.fullmatch(r"(?:tcp:)?([\w.\-]+):(\d+)", url.strip(), flags=re.I)
    if not m:
        raise ArmFlowError(f"hw_server url must look like tcp:127.0.0.1:3121, got {url!r}")
    host, port = m.group(1), int(m.group(2))
    if _port_open(host, port):
        return "running"
    if host not in ("127.0.0.1", "localhost"):
        raise ArmFlowError(f"No hw_server answers at {host}:{port}.")
    exe = find_tool("hw_server", vivado_path)
    cmd = (["cmd", "/d", "/c", "call", exe] if os.name == "nt" else [exe]) + ["-s", f"tcp::{port}"]
    subprocess.Popen(
        cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
        start_new_session=os.name != "nt",
    )  # fmt: skip
    deadline = time.time() + 20
    while time.time() < deadline:
        if _port_open("127.0.0.1", port):
            return "started"
        time.sleep(0.5)
    raise ArmFlowError(f"Started hw_server but nothing listens on port {port} after 20 s.")


# --------------------------------------------------------------------------- process jobs


@dataclass
class ProcessJob:
    job_id: str
    kind: str
    log_path: Path
    started: float = field(default_factory=time.time)
    proc: subprocess.Popen | None = None
    tree: ProcessTree | None = None
    done: threading.Event = field(default_factory=threading.Event)
    returncode: int | None = None
    result: dict | None = None
    cleanup: list[Path] = field(default_factory=list)
    post: Callable[[dict], dict] | None = None  # adds to the parsed result (e.g. symbol names)


class ProcessJobs:
    """Background subprocesses with bounded waits. One job per `lane` at a time."""

    def __init__(self) -> None:
        self._jobs: dict[str, ProcessJob] = {}
        self._order: deque[str] = deque(maxlen=20)
        self._lane: dict[str, str] = {}
        self._lock = threading.Lock()
        self._n = 0

    def running(self, lane: str) -> ProcessJob | None:
        with self._lock:
            jid = self._lane.get(lane)
            job = self._jobs.get(jid) if jid else None
            return job if job and not job.done.is_set() else None

    def start(
        self,
        kind: str,
        lane: str,
        cmd: list[str],
        env: dict | None = None,
        cwd: str | None = None,
        cleanup: list[Path] | None = None,
        post: Callable[[dict], dict] | None = None,
    ) -> ProcessJob:
        busy = self.running(lane)
        if busy:
            raise ArmFlowError(
                f"A {busy.kind} job is still running ({busy.job_id}). Collect it with "
                f"job_status('{busy.job_id}') before starting another."
            )
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        with self._lock:
            self._n += 1
            jid = f"{kind}-{self._n}-{uuid.uuid4().hex[:4]}"
        job = ProcessJob(
            jid, kind, LOG_DIR / f"{jid}.log", cleanup=list(cleanup or []), post=post
        )
        log = open(job.log_path, "w", encoding="utf-8", errors="replace")  # noqa: SIM115
        try:
            job.tree = ProcessTree(
                cmd,
                stdout=log,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                env={**os.environ, **(env or {})},
                cwd=cwd,
                creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            job.proc = job.tree.proc
        except OSError as exc:
            log.close()
            raise ArmFlowError(f"Could not start {cmd[0]}: {exc}") from exc
        with self._lock:
            self._jobs[jid] = job
            self._order.append(jid)
            self._lane[lane] = jid
        threading.Thread(target=self._reap, args=(job, log), daemon=True).start()
        return job

    def _reap(self, job: ProcessJob, log) -> None:
        assert job.proc
        job.returncode = job.proc.wait()
        if job.tree:
            job.tree.terminate_tree()  # Vitis leaves a Java server behind that locks the workspace
        log.close()
        text = job.log_path.read_text(encoding="utf-8", errors="replace")
        found = re.findall(r"^VMCP_RESULT (\{.*\})\s*$", text, flags=re.M)
        if found:
            try:
                job.result = json.loads(found[-1])
            except ValueError:
                job.result = None
        if job.result is None:
            job.result = parse_kv_result(text)
        if job.post is not None and job.result.get("status") != "error":
            try:
                job.result = job.post(job.result)
            except Exception as exc:  # never lose the result over an annotation
                job.result["symbols_error"] = f"{type(exc).__name__}: {exc}"
        for p in job.cleanup:
            shutil.rmtree(p, ignore_errors=True) if p.is_dir() else p.unlink(missing_ok=True)
        job.done.set()

    def get(self, job_id: str | None) -> ProcessJob | None:
        with self._lock:
            if not job_id:
                job_id = self._order[-1] if self._order else None
            return self._jobs.get(job_id) if job_id else None

    def owns(self, job_id: str) -> bool:
        with self._lock:
            return job_id in self._jobs

    def wait(self, job: ProcessJob, wait: float) -> dict[str, object]:
        job.done.wait(max(0.0, wait))
        return self.describe(job)

    def describe(self, job: ProcessJob) -> dict[str, object]:
        text = ""
        try:
            text = job.log_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            pass
        if not job.done.is_set():
            return {
                "status": "running",
                "job_id": job.job_id,
                "kind": job.kind,
                "elapsed_s": round(time.time() - job.started, 1),
                "output_tail": tail(text, 1500),
                "log": str(job.log_path),
            }
        res = dict(job.result or {})
        status = res.pop("status", None) or ("ok" if job.returncode == 0 else "error")
        out: dict[str, object] = {
            "status": status,
            "job_id": job.job_id,
            "kind": job.kind,
            "elapsed_s": round(time.time() - job.started, 1),
            **res,
            "log": str(job.log_path),
        }
        problems = compile_problems(text)
        if status == "ok" and job.kind != "build":  # BSP (re)builds print many harmless warnings
            problems = [p for p in problems if ": warning:" not in p]
        if problems:
            key = (
                "compile_errors"
                if any(": warning:" not in p for p in problems)
                else "compile_warnings"
            )
            out[key] = problems
        if status != "ok":
            out.setdefault("error", f"{job.kind} failed (exit code {job.returncode}).")
            # With parsed compiler errors the raw output is mostly long command lines.
            out["output_tail"] = tail(strip_noise(text), 1200 if problems else MAX_LOG_RETURN)
        return out


def tail(text: str, n: int) -> str:
    return text if len(text) <= n else "...\n" + text[-n:]


def strip_noise(text: str) -> str:
    return "\n".join(
        line for line in text.splitlines()
        if not line.startswith(("VMCP_RESULT", "****** ", "    ** Copyright"))
    )  # fmt: skip


_GCC = re.compile(
    r"^(?P<file>(?:[A-Za-z]:)?[^:\s][^:]*\.(?:c|h|cpp|cc|hpp|S|s)):(?P<line>\d+):(?:\d+:)?\s*"
    r"(?P<kind>error|warning|fatal error):\s*(?P<msg>.*)$"
)


def compile_problems(text: str, limit: int = 25) -> list[str]:
    """gcc 'file:line: error: msg' lines (errors first), plus linker 'undefined reference'."""
    errors, warnings = [], []
    for line in text.splitlines():
        line = line.strip()
        m = _GCC.match(line)
        if m:
            entry = f"{Path(m['file']).name}:{m['line']}: {m['kind']}: {m['msg']}"
            (warnings if m["kind"] == "warning" else errors).append(entry)
        elif "undefined reference to" in line or "No rule to make target" in line:
            errors.append(line[-300:])
    seen, out = set(), []
    for e in errors + warnings:
        if e not in seen:
            seen.add(e)
            out.append(e)
    return out[:limit]


def parse_kv_result(text: str) -> dict[str, object]:
    """XSDB scripts print `VMCP key=value`; a `VMCP status=error` line marks failure."""
    out: dict[str, object] = {}
    for line in text.splitlines():
        if not line.startswith("VMCP "):
            continue
        key, sep, value = line[5:].partition("=")
        if not sep:
            continue
        key = key.strip()
        if key in out:
            prev = out[key]
            out[key] = (prev if isinstance(prev, list) else [prev]) + [value]
        else:
            out[key] = value
    return out


# --------------------------------------------------------------------------- Vitis


_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,40}$")
VALID_LIBS = {
    "lwip220",
    "lwip213",
    "xilffs",
    "xilisf",
    "xilsecure",
    "xilpm",
    "xiltimer",
    "libmetal",
    "openamp",
}


def check_name(value: str, what: str) -> str:
    value = (value or "").strip()
    if not _NAME.match(value):
        raise ArmFlowError(f"invalid {what}: {value!r} (letters, digits, _; start with a letter)")
    return value


def abs_dir(path: str, what: str) -> Path:
    p = Path(path).expanduser()
    if not p.is_absolute():
        raise ArmFlowError(f"{what} must be an absolute path: {path}")
    if len(str(p)) > 80:
        raise ArmFlowError(
            f"{what} is {len(str(p))} characters; keep it under 80 (Windows path limit)."
        )
    return p


def abs_file(path: str, what: str, suffixes: tuple[str, ...]) -> Path:
    p = Path(path).expanduser()
    if not p.is_absolute() or not p.is_file():
        raise ArmFlowError(f"{what} not found (absolute path needed): {path}")
    if suffixes and p.suffix.lower() not in suffixes:
        raise ArmFlowError(f"{what} must be one of {suffixes}: {p}")
    return p


def vitis_args_file(args: dict) -> Path:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    f = LOG_DIR / f"args-{uuid.uuid4().hex}.json"
    f.write_text(json.dumps(args), encoding="utf-8")
    return f


def vitis_command(vitis: str) -> list[str]:
    if os.name == "nt":
        return ["cmd", "/d", "/c", "call", vitis, "-s", str(RUNNER)]
    return [vitis, "-s", str(RUNNER)]


def platform_args(
    workspace: str, xsa: str, name: str, os_name: str, cpu: str, libs, overwrite: bool
) -> dict:
    ws = abs_dir(workspace, "workspace")
    x = abs_file(xsa, "xsa", (".xsa",))
    os_name = {"standalone": "standalone", "baremetal": "standalone", "freertos": "freertos"}.get(
        (os_name or "").strip().lower()
    )
    if not os_name:
        raise ArmFlowError(
            "os must be standalone or freertos (Linux needs PetaLinux, not this tool)"
        )
    libs = [lib.strip() for lib in (libs or []) if lib.strip()]
    bad = [lib for lib in libs if lib not in VALID_LIBS]
    if bad:
        raise ArmFlowError(f"unknown BSP libraries {bad}. Known: {sorted(VALID_LIBS)}")
    name = check_name(name, "platform name")
    cpu = check_name(cpu, "cpu")
    return {
        "op": "platform", "workspace": str(ws), "xsa": str(x), "name": name, "os": os_name,
        "cpu": cpu, "domain": f"{os_name}_{cpu}", "libs": libs, "overwrite": bool(overwrite),
    }  # fmt: skip


def source_list(sources) -> list[str]:
    out = []
    for s in sources or []:
        p = abs_file(s, "source file", (".c", ".h", ".cpp", ".cc", ".hpp", ".s", ".S"))
        out.append(str(p))
    if len({Path(s).name.lower() for s in out}) != len(out):
        raise ArmFlowError("two source files have the same file name")
    return out


# Vitis 2025.2 application templates (standalone and FreeRTOS, Zynq-7000).
TEMPLATES = {
    "hello_world", "empty_application", "lwip_echo_server", "lwip_udp_perf_client",
    "lwip_udp_perf_server", "lwip_tcp_perf_client", "lwip_tcp_perf_server", "memory_tests",
    "peripheral_tests", "dhrystone", "zynq_fsbl", "freertos_hello_world",
    "freertos_lwip_echo_server", "freertos_lwip_tcp_perf_client", "freertos_lwip_tcp_perf_server",
}  # fmt: skip
COMPAT_HEADER = "vmcp_compat.h"
COMPAT_SOURCE = "vmcp_compat.c"
# Old SDK lwIP echo-server main.c calls platform_enable_interrupts(). With the 2025.2 system-device-
# tree BSP, init_platform() sets up the timer interrupt itself (xiltimer) and the function is gone.
_COMPAT_C = """/* Generated by vivado-mcp: functions old (SDK) template code calls that Vitis 2025.2 removed.
 * Weak, so a real definition anywhere in the app wins. Regenerated on every build. */
void __attribute__((weak)) platform_enable_interrupts(void) {}
"""


def compat_files(inc: Path) -> dict[str, str]:
    return {COMPAT_HEADER: compat_header(inc / "xparameters.h"), COMPAT_SOURCE: _COMPAT_C}


def platform_domain(ws: Path, platform: str) -> tuple[str, Path]:
    """(domain name, its include dir) of a built platform in the workspace."""
    sw = sorted((ws / platform / "export").glob("*/sw/*/include/xparameters.h"))
    if not sw:
        raise ArmFlowError(
            f"Platform '{platform}' is not built in {ws} (no export/*/sw/*/include/xparameters.h). "
            "Run create_arm_platform first."
        )
    inc = sw[0].parent
    return inc.parent.name, inc


def compat_header(xparameters_h: Path) -> str:
    """Aliases for the pre-2023 SDK names that lab code uses, from the new SDT xparameters.h.

    New BSPs only define XPAR_<INSTANCE>_BASEADDR and the drivers take base addresses, so
    XPAR_<X>_DEVICE_ID and XPAR_<IP>_S00_AXI_BASEADDR (old custom-IP naming) can map onto it.
    """
    bases = []
    for line in xparameters_h.read_text(errors="replace").splitlines():
        m = re.match(r"#define\s+XPAR_(\w+?)_BASEADDR\s", line)
        if m and m.group(1) not in bases:
            bases.append(m.group(1))
    out = [
        "/* Generated by vivado-mcp. Force-included before every source file (-include).",
        " * Maps old (SDK / pre-2023 Vitis) xparameters names onto the new BASEADDR names.",
        " * Regenerated on every build: do not edit. */",
        "#ifndef VMCP_COMPAT_H",
        "#define VMCP_COMPAT_H",
        '#include "xparameters.h"',
    ]
    for x in bases:
        for old in (f"XPAR_{x}_DEVICE_ID", f"XPAR_{x}_S00_AXI_BASEADDR"):
            out += [f"#ifndef {old}", f"#define {old} XPAR_{x}_BASEADDR", "#endif"]
        m = re.fullmatch(
            r"X(GPIOPS|UARTPS|EMACPS|SCUGIC|SCUTIMER|SCUWDT|DEVCFG|DMAPS|XADCPS)_(\d+)", x
        )
        if m:  # old instance names: XPAR_PS7_GPIO_0_DEVICE_ID, XPAR_PS7_SCUGIC_0_DEVICE_ID, ...
            old_inst = {
                "GPIOPS": "PS7_GPIO", "UARTPS": "PS7_UART", "EMACPS": "PS7_ETHERNET",
                "SCUGIC": "PS7_SCUGIC", "SCUTIMER": "PS7_SCUTIMER", "SCUWDT": "PS7_SCUWDT",
                "DEVCFG": "PS7_DEV_CFG", "DMAPS": "PS7_DMA_S", "XADCPS": "PS7_XADC",
            }[m.group(1)] + f"_{m.group(2)}"  # fmt: skip
            if m.group(1) == "UARTPS":
                continue  # ps7_uart_1 is often XUARTPS_0: a wrong guess would be silent
            out += [
                f"#ifndef XPAR_{old_inst}_DEVICE_ID",
                f"#define XPAR_{old_inst}_DEVICE_ID XPAR_{x}_BASEADDR",
                "#endif",
                f"#ifndef XPAR_{old_inst}_BASEADDR",
                f"#define XPAR_{old_inst}_BASEADDR XPAR_{x}_BASEADDR",
                "#endif",
            ]
    out += ["#endif", ""]
    return "\n".join(out)


def app_args(
    workspace: str, name: str, platform: str, template: str, sources, remove_files, overwrite: bool
) -> dict:
    ws = abs_dir(workspace, "workspace")
    name = check_name(name, "app name")
    platform = check_name(platform, "platform name")
    template = (template or "").strip().lower()
    if template not in TEMPLATES:
        raise ArmFlowError(f"unknown template {template!r}. Templates: {sorted(TEMPLATES)}")
    domain, inc = platform_domain(ws, platform)
    if template.startswith("freertos") != domain.startswith("freertos"):
        raise ArmFlowError(f"template {template} does not match the platform's domain {domain}")
    if "lwip" in template and not list((inc.parent / "lib").glob("liblwip*")):
        raise ArmFlowError(
            f"template {template} needs the lwIP library in the BSP. Recreate the platform with "
            "libs=['lwip220'] (create_arm_platform(..., overwrite=true))."
        )
    return {
        "op": "app", "workspace": str(ws), "name": name, "platform": platform, "domain": domain,
        "template": template, "sources": source_list(sources),
        "remove_files": [Path(f).name for f in (remove_files or [])],
        "generated": compat_files(inc),
        "force_include": COMPAT_HEADER, "overwrite": bool(overwrite),
    }  # fmt: skip


def build_args(workspace: str, name: str, sources, remove_files) -> dict:
    ws = abs_dir(workspace, "workspace")
    name = check_name(name, "app name")
    if not (ws / name).is_dir():
        raise ArmFlowError(
            f"Application '{name}' does not exist in {ws}. Create it with create_arm_app."
        )
    args = {
        "op": "build", "workspace": str(ws), "name": name, "sources": source_list(sources),
        "remove_files": [Path(f).name for f in (remove_files or [])],
    }  # fmt: skip
    platform = app_platform(ws / name)
    if platform:
        try:
            _, inc = platform_domain(ws, platform)
            args["generated"] = compat_files(inc)
            args["force_include"] = COMPAT_HEADER
        except ArmFlowError:
            pass
    return args


def app_platform(app_dir: Path) -> str | None:
    """Platform name of an app (from its vitis-comp.json)."""
    try:
        name = json.loads((app_dir / "vitis-comp.json").read_text(errors="replace")).get("platform")
    except (OSError, ValueError):
        return None
    return name if isinstance(name, str) and _NAME.match(name) else None


# --------------------------------------------------------------------------- XSDB


def unpack_xsa(xsa: Path) -> tuple[Path, Path | None, Path | None]:
    """Extract the .bit and ps7_init.tcl from an XSA (a zip) into a temp folder."""
    tmp = Path(tempfile.mkdtemp(prefix="vmcp_xsa_"))
    bit = init = None
    with zipfile.ZipFile(xsa) as z:
        for info in z.infolist():
            name = Path(info.filename).name
            if not name or ".." in info.filename:
                continue
            if name.endswith(".bit") or name == "ps7_init.tcl":
                target = tmp / name
                target.write_bytes(z.read(info))
                if name.endswith(".bit"):
                    bit = target
                else:
                    init = target
    return tmp, bit, init


def xsdb_url(url: str) -> str:
    """Vivado takes 'localhost:3121'; XSDB needs 'tcp:host:port' ("Invalid transport name")."""
    m = re.fullmatch(r"(?:tcp:)?([\w.\-]+):(\d+)", (url or "").strip(), flags=re.I)
    if not m:
        raise ArmFlowError(f"hw_server url must look like localhost:3121, got {url!r}")
    host = "127.0.0.1" if m.group(1).lower() == "localhost" else m.group(1)  # skip the ::1 try
    return f"tcp:{host}:{m.group(2)}"


def _tcl_path(p: Path) -> str:
    text = p.as_posix()
    if any(c in text for c in '{}"[]$\\;'):
        raise ArmFlowError(f"path has characters Tcl cannot take safely: {text}")
    return "{" + text + "}"


_XSDB_PRELUDE = r"""
proc vmcp {k v} { puts "VMCP $k=[string map {\n { }} $v]"; flush stdout }
proc vmcp_fail {msg} { vmcp status error; vmcp error $msg; exit 1 }
proc vmcp_connect {url} {
    if {[catch {connect -url $url} e]} {
        vmcp_fail "Cannot reach hw_server at $url ($e). Is the board's JTAG/PROG USB connected and powered?"
    }
    set t {}
    catch {set t [targets -target-properties]}
    if {[catch {targets -set -nocase -filter {name =~ "APU*"}} e]} {
        vmcp_fail "No Zynq APU target on the JTAG chain. Board powered on, JTAG cable connected, and boot mode jumpers set to JTAG? ([join [targets] { }])"
    }
}
proc vmcp_cpu {n} {
    if {[catch {targets -set -nocase -filter "name =~ \"*Cortex-A9*#$n*\""} e]} {
        if {[catch {targets -set -nocase -filter "name =~ \"*A9*#$n\""} e]} {
            vmcp_fail "ARM core #$n not found: [join [targets] { | }]"
        }
    }
}
"""


def build_run_script(
    elf: Path, bit: Path | None, ps7_init: Path | None, url: str, cpu: int, reset: bool, run: bool
) -> str:
    s = _XSDB_PRELUDE + f"vmcp_connect {{{xsdb_url(url)}}}\n"
    if reset:
        s += 'if {[catch {rst -system} e]} { vmcp_fail "rst -system failed: $e" }\nafter 1000\n'
    if bit:
        s += f'if {{[catch {{fpga -file {_tcl_path(bit)}}} e]}} {{ vmcp_fail "Programming the FPGA failed: $e" }}\n'
        s += "vmcp bitstream_loaded 1\n"
    s += 'targets -set -nocase -filter {name =~ "APU*"}\n'
    if ps7_init:
        s += f"source {_tcl_path(ps7_init)}\n"
        s += 'if {[catch {ps7_init} e]} { vmcp_fail "ps7_init failed: $e" }\n'
        s += "catch {ps7_post_config}\nvmcp ps7_init done\n"
    s += f"vmcp_cpu {cpu}\n"
    s += "catch {stop}\n"
    s += f'if {{[catch {{dow {_tcl_path(elf)}}} e]}} {{ vmcp_fail "Downloading the ELF failed: $e" }}\n'
    s += f"vmcp elf {elf.as_posix()}\n"
    if run:
        s += 'if {[catch {con} e]} { vmcp_fail "Starting the program failed: $e" }\nafter 300\n'
        s += "catch {vmcp state [state]}\n"
    else:
        s += "vmcp state stopped_at_entry\n"
    s += "vmcp status ok\ndisconnect\nexit 0\n"
    return s


def build_mem_script(url: str, address: int, count: int, write: list[int] | None, cpu: int) -> str:
    s = _XSDB_PRELUDE + f"vmcp_connect {{{xsdb_url(url)}}}\nvmcp_cpu {cpu}\n"
    if write:
        words = " ".join(f"0x{w & 0xFFFFFFFF:08X}" for w in write)
        s += (
            f"if {{[catch {{mwr -force 0x{address:08X} [list {words}]}} e]}} "
            '{ vmcp_fail "Write failed: $e (address mapped? PL configured?)" }\n'
            f"vmcp written {len(write)}\n"
        )
    s += (
        f"if {{[catch {{mrd -force -value 0x{address:08X} {count}}} v]}} "
        '{ vmcp_fail "Read failed: $v (address mapped? PL configured? A hung AXI read means the'
        ' peripheral does not answer.)" }\n'
        "set i 0\nforeach w $v { vmcp word [format 0x%08X [expr {"
        f"0x{address:08X} + 4*$i"
        "}]]:[format 0x%08X $w]; incr i }\n"
        "vmcp status ok\ndisconnect\nexit 0\n"
    )
    return s


def build_state_script(url: str, cpu: int, action: str) -> str:
    s = _XSDB_PRELUDE + f"vmcp_connect {{{xsdb_url(url)}}}\nvmcp_cpu {cpu}\n"
    if action == "stop":
        s += "catch {stop}\nafter 200\n"
    elif action == "continue":
        s += "catch {con}\nafter 200\n"
    s += (
        "catch {vmcp state [state]}\n"
        "if {![catch {rrd pc} pc]} { vmcp pc [string trim $pc] }\n"
        "if {![catch {bt} b]} { vmcp backtrace [string map {\\n { | }} [string trim $b]] }\n"
        "vmcp targets [string map {\\n { | }} [targets]]\n"
        "vmcp status ok\ndisconnect\nexit 0\n"
    )
    return s


# --------------------------------------------------------------------------- UART


UART_LOG_DIR = Path.home() / ".vivado_mcp" / "logs" / "uart"
UART_LOG_CAP = 10 * 1024 * 1024  # bytes written per open; then the live log pauses


class LiveLog:
    """Timestamped UART lines appended to a file a person can follow live (Get-Content -Wait).

    Bounded without rotation (renaming a file another program has open fails on Windows):
    identical consecutive lines are written once plus "[previous line repeated N times]",
    and after `cap` bytes writing pauses with a marker line. The file is appended to across
    opens so a running viewer keeps working; it starts empty again once it exceeds the cap.
    """

    def __init__(self, path: Path, cap: int = UART_LOG_CAP) -> None:
        self.path, self.cap = path, cap
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.is_file() and path.stat().st_size > cap:
            path.write_text("")  # start over instead of growing forever
        self._f = open(path, "a", encoding="utf-8", errors="replace")  # noqa: SIM115
        self.written = 0
        self.paused = False
        self._last: str | None = None
        self._repeats = 0
        self._last_flush = time.time()

    def _emit(self, text: str) -> None:
        if self.paused:
            return
        line = f"{time.strftime('%H:%M:%S')}.{int(time.time() * 1000) % 1000:03d}  {text}\n"
        if self.written + len(line) > self.cap:
            self.paused = True
            line = (f"--- live log paused: {self.cap // (1024 * 1024)} MB written since the port was "
                    "opened. The program prints too much; uart_monitor(action='read') still works. "
                    "Re-open the port to resume. ---\n")  # fmt: skip
        self._f.write(line)
        self.written += len(line)
        if self.paused:
            self._f.flush()

    def _flush_repeats(self) -> None:
        if self._repeats:
            self._emit(f"[previous line repeated {self._repeats} more times]")
            self._repeats = 0

    def line(self, text: str) -> None:
        if text == self._last:
            self._repeats += 1
            return
        self._flush_repeats()
        self._last = text
        self._emit(text)

    def tick(self) -> None:
        """Called by the reader loop: make output visible, report pending repeats each second."""
        if self._repeats and time.time() - self._last_flush >= 1.0:
            self._flush_repeats()
        if time.time() - self._last_flush >= 0.2:
            self._f.flush()
            self._last_flush = time.time()

    def note(self, text: str) -> None:
        self._flush_repeats()
        self._last = None  # the next line is shown even if it repeats the one before the note
        self._f.write(f"===== {time.strftime('%Y-%m-%d %H:%M:%S')}  {text} =====\n")
        self._f.flush()

    def close(self) -> None:
        try:
            self._flush_repeats()
            self.note("port closed")
            self._f.close()
        except (OSError, ValueError):
            pass


def live_log_path(port: str) -> Path:
    """uart_COM3.log, not COM3.log: COM1-9 / LPT / CON / NUL are reserved device names on
    Windows, and PowerShell (Get-Content, Test-Path) resolves "COM3.log" to the serial device."""
    return UART_LOG_DIR / ("uart_" + re.sub(r"[^A-Za-z0-9_.-]", "_", Path(port).name) + ".log")


VIEWER_ENV = "VIVADO_MCP_UART_VIEWER"  # "0" = never open the live UART window


def open_viewer(port: str, path: Path) -> str:
    """Open a terminal window that follows the live UART log, once per port.

    Returns opened | already_open | disabled | unsupported | failed: <reason>.
    """
    if os.environ.get(VIEWER_ENV, "").strip().lower() in {"0", "false", "no", "off"}:
        return "disabled"
    from vivado_mcp.winproc import open_log_window  # noqa: PLC0415

    name = Path(port).name
    return open_log_window(
        path,
        f"UART {name} (live) - close this window any time",
        f"Live output of {name}. The board program keeps running if you close this window.",
    )


def live_view_command(path: Path) -> str:
    """A command the user can paste to watch the log live."""
    if os.name == "nt":
        return f"Get-Content -Wait -Tail 50 -Encoding UTF8 '{path}'"
    return f"tail -n 50 -F '{path}'"


class UartMonitor:
    """Background reader of one serial port with a bounded, de-duplicated line buffer.

    Every received line also goes to a LiveLog file (UART_LOG_DIR/uart_<port>.log) so a person can
    watch the board's output live while the agent keeps reading it here (Windows lets only
    one program open a COM port).
    """

    STALL_S = 20.0  # read() reopens the port after this many seconds without bytes

    def __init__(self, port: str, baud: int, max_lines: int = 2000, log: bool = True) -> None:
        try:
            import serial  # noqa: PLC0415 - optional dependency
        except ImportError as exc:
            raise ArmFlowError(
                "pyserial is not installed. Install it in the MCP server's environment: "
                "uv pip install pyserial (or pip install pyserial)."
            ) from exc
        self._serial_mod = serial
        self.port, self.baud = port, baud
        self._ser_lock = threading.Lock()  # the reader thread and reopen() swap the handle
        self._ser = self._open_port()
        self.last_rx = time.time()  # last time bytes arrived (or the port was (re)opened)
        self.reopens = 0
        self._last_reopen = 0.0
        self.read_errors = 0
        self.last_error: str | None = None
        self._lines: deque[list] = deque(maxlen=max_lines)  # [seq, text, repeat_count]
        self._seq = 0
        self._read_seq = 0
        self._partial = b""
        self.bytes_in = 0
        self.dropped = 0
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self.started = time.time()
        self.live: LiveLog | None = None
        if log:
            try:
                self.live = LiveLog(live_log_path(port))
                self.live.note(f"{port} opened at {baud} baud")
            except OSError:
                self.live = None  # the agent's buffer still works without the file
        self._thread = threading.Thread(target=self._run, name=f"uart-{port}", daemon=True)
        self._thread.start()

    def _open_port(self):
        try:
            return self._serial_mod.Serial(self.port, self.baud, timeout=0.2)
        except Exception as exc:  # serial.SerialException and OSError
            raise ArmFlowError(
                f"Cannot open {self.port}: {exc}. Is another terminal using it?"
            ) from exc

    def reopen(self, reason: str) -> bool:
        """Close and reopen the port: a Windows COM handle can stop delivering bytes without
        any error (seen after board resets); a fresh handle receives again at once."""
        with self._ser_lock:
            try:
                self._ser.close()
            except Exception:
                pass
            try:
                self._ser = self._open_port()
            except ArmFlowError as exc:
                self.last_error = str(exc)
                return False
            self.reopens += 1
            self._last_reopen = self.last_rx = time.time()
        if self.live:
            self.live.note(f"{self.port} reopened ({reason})")
        return True

    def _run(self) -> None:
        failures = 0
        while not self._stop.is_set():
            try:
                with self._ser_lock:
                    chunk = self._ser.read(4096)
                failures = 0
            except Exception as exc:
                self.read_errors += 1
                self.last_error = f"{type(exc).__name__}: {exc}"
                failures += 1
                time.sleep(0.5)
                if failures >= 3 and not self._stop.is_set():
                    self.reopen("read errors")
                    failures = 0
                continue
            if chunk:
                self.ingest(chunk)
            if self.live:
                self.live.tick()

    def ingest(self, chunk: bytes) -> None:
        """Split received bytes into lines for the agent's buffer and the live log."""
        self.last_rx = time.time()
        self.bytes_in += len(chunk)
        data = self._partial + chunk
        parts = re.split(rb"\r\n|\n|\r", data)
        self._partial = parts.pop()
        if len(self._partial) > 4096:  # no newline for a long time: flush as a line
            parts.append(self._partial)
            self._partial = b""
        with self._lock:
            for raw in parts:
                text = raw.decode("utf-8", errors="replace")[:500]
                if not text.strip():
                    continue
                if self.live:
                    self.live.line(text)
                last = self._lines[-1] if self._lines else None
                if last is not None and last[1] == text and last[0] > self._read_seq:
                    last[2] += 1  # collapse a line printed again and again (not yet read)
                    continue
                if len(self._lines) == self._lines.maxlen:
                    self.dropped += 1
                self._seq += 1
                self._lines.append([self._seq, text, 1])

    def read(self, max_lines: int = 100, only_new: bool = True) -> dict[str, object]:
        max_lines = max(1, int(max_lines))  # items[-0:] would return everything
        silent = time.time() - self.last_rx
        reopened = False
        if silent >= self.STALL_S and time.time() - self._last_reopen >= self.STALL_S:
            # Nothing for a while: maybe the program is quiet, maybe the handle stalled. A
            # reopen costs nothing, so do it rather than return empty reads forever.
            reopened = self.reopen(f"no bytes for {silent:.0f} s")
        with self._lock:
            items = [x for x in self._lines if not only_new or x[0] > self._read_seq]
            skipped = max(0, len(items) - max_lines)
            items = items[-max_lines:]
            if items:
                self._read_seq = max(self._read_seq, items[-1][0])
            if skipped:
                self._read_seq = max(self._read_seq, self._seq)
        lines = [t if n == 1 else f"{t}    [repeated {n} times]" for _, t, n in items]
        out: dict[str, object] = {
            "port": self.port,
            "baud": self.baud,
            "lines": lines,
            "bytes_received": self.bytes_in,
            "seconds_open": round(time.time() - self.started, 1),
        }
        if skipped:
            out["skipped_older_lines"] = skipped
        if reopened:
            out["note"] = (
                f"No bytes for {silent:.0f} s, so the port was reopened (a stalled COM handle "
                "receives nothing without any error). Read again: if it stays empty the program "
                "prints nothing (check it runs with arm_state)."
            )
        if self.last_error:
            out["last_error"] = self.last_error
            out["read_errors"] = self.read_errors
        if self.dropped:
            out["buffer_overflow_lines"] = self.dropped
        rate = self.bytes_in / max(1.0, time.time() - self.started)
        if rate > 2000:
            out["warning"] = (
                f"The program prints ~{int(rate)} bytes/s. Print only when something changes "
                "(e.g. on a key press), not on every loop iteration."
            )
        return out

    def mark(self, text: str) -> None:
        """Insert a separator (e.g. a program restart) into the buffer and the live log.

        Without it a restarted program's banner equals the previous run's last-but-one line
        and disappears in the repeat collapsing.
        """
        with self._lock:
            self._seq += 1
            self._lines.append([self._seq, f"----- {text} -----", 1])
            if self.live:
                self.live.note(text)

    def write(self, text: str) -> int:
        with self._ser_lock:
            return self._ser.write(text.encode("utf-8"))

    def close(self) -> None:
        self._stop.set()
        self._thread.join(timeout=2)
        try:
            with self._ser_lock:
                self._ser.close()
        except Exception:
            pass
        if self.live:
            self.live.close()


def list_serial_ports() -> list[dict[str, str]]:
    try:
        from serial.tools import list_ports  # noqa: PLC0415
    except ImportError as exc:
        raise ArmFlowError("pyserial is not installed (uv pip install pyserial).") from exc
    out = []
    for p in list_ports.comports():
        desc = f"{p.description} {p.hwid}"
        out.append(
            {
                "port": p.device,
                "description": p.description,
                "hwid": p.hwid,
                # ZedBoard USB-UART is a Cypress CY7C64225 (VID 04B4); JTAG is Digilent FTDI (0403).
                "likely_zedboard_uart": str("04B4" in desc.upper() or "CYPRESS" in desc.upper()),
            }
        )
    return out
