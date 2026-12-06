"""Runs INSIDE `vitis -s` (Vitis' own Python with the `vitis` module). Not imported by the server.

Arguments come from the JSON file named by the VMCP_VITIS_ARGS environment variable, so no user
text is ever pasted into code. Progress goes to stdout; the outcome is ONE line
`VMCP_RESULT <json>` that arm_flow.py parses.

Verified on Vitis 2025.2:
  * create_platform_component(name, hw_design=<xsa>, os, cpu, domain_name) + build() ~50 s.
  * The BSP is generated from a system device tree: xparameters.h has XPAR_<INSTANCE>_BASEADDR
    (custom IP: XPAR_MY_KEYPAD_0_BASEADDR) and NO *_DEVICE_ID macros; drivers take base addresses.
  * An app compiles ONLY the files listed in src/UserConfig.cmake (USER_COMPILE_SOURCES), set
    when the app is created. Files copied into src/ later are silently ignored, so sync_sources
    rewrites that list on every create/build.
  * `vitis -s` leaves its Java server running (workspace stays locked); the caller kills the tree.
"""

import json
import os
import re
import shutil
import sys
import traceback
from pathlib import Path

_MAIN = re.compile(r"\b(?:int|void)\s+main\s*\(")
_COMPILED = {".c", ".cpp", ".cc", ".cxx", ".s", ".S"}


def emit(result):
    print("VMCP_RESULT " + json.dumps(result), flush=True)


def xparams(platform_dir: Path, domain: str):
    """XPAR_*_BASEADDR macros from the BSP's xparameters.h (what C code must use)."""
    hits = sorted(platform_dir.glob(f"**/{domain}/**/include/xparameters.h")) or sorted(
        platform_dir.glob("**/include/xparameters.h")
    )
    if not hits:
        return None, []
    pl, ps, irq = [], [], []
    for line in hits[0].read_text(errors="replace").splitlines():
        # Fabric interrupt IDs for XScuGic_Connect (e.g. XPAR_FABRIC_BTNS_INTR 29).
        mi = re.match(r"#define\s+(XPAR_FABRIC_\w+_INTR)\s+(\d+)\s*$", line)
        if mi and f"{mi.group(1)} {mi.group(2)}" not in irq:
            irq.append(f"{mi.group(1)} {mi.group(2)}")
        m = re.match(r"#define\s+(XPAR_(\w+)_BASEADDR)\s+(0x[0-9a-fA-F]+)\s*$", line)
        if not m:
            continue
        entry = f"{m.group(1)} {m.group(3)}"
        if 0x40000000 <= int(m.group(3), 16) < 0xC0000000:  # M_AXI_GP0/GP1: the PL peripherals
            if entry not in pl:
                pl.append(entry)
        elif re.fullmatch(r"X[A-Z]+_\d+", m.group(2)) and entry not in ps:  # driver instances
            ps.append(entry)
    out = {"pl_peripherals": pl, "ps_peripherals": ps}
    if irq:
        out["pl_interrupts"] = irq
    return str(hits[0]), out


def main():
    import vitis  # noqa: PLC0415 - only exists inside `vitis -s`

    args = json.loads(Path(os.environ["VMCP_VITIS_ARGS"]).read_text())
    op = args["op"]
    ws = Path(args["workspace"])
    ws.mkdir(parents=True, exist_ok=True)
    client = vitis.create_client()
    try:
        client.set_workspace(str(ws))
        if op == "platform":
            emit(do_platform(client, ws, args))
        elif op == "app":
            emit(do_app(client, ws, args))
        elif op == "build":
            emit(do_build(client, ws, args))
        else:
            emit({"status": "error", "error": f"unknown op {op}"})
    except Exception as exc:  # report everything; the server turns it into a tool error
        traceback.print_exc()
        msg = re.sub(r"\x1b\[[0-9;]*m", "", f"{type(exc).__name__}: {exc}")
        if "requires at least one timer" in msg:
            msg = (
                "This template needs a timer in the hardware (Vitis 2025.2 lwIP templates use a "
                "TTC; older SDK labs used the SCU timer and turned TTC0 off). Enable TTC0: "
                "create_zynq_system(ps_peripherals=[..., 'TTC0']) or set "
                "CONFIG.PCW_TTC0_PERIPHERAL_ENABLE 1 on the PS, rebuild the hardware, then "
                "create_arm_platform(..., overwrite=true). Original error: " + msg[:600]
            )
        if "already in use" in msg:
            msg += (
                " Another Vitis (IDE or an earlier script) has this workspace open. Close it, or"
                " use another workspace folder."
            )
        emit({"status": "error", "error": msg})
    finally:
        try:
            vitis.dispose()
        except Exception:
            pass


def do_platform(client, ws: Path, a):
    name, domain = a["name"], a["domain"]
    pdir = ws / name
    if pdir.exists():
        if not a.get("overwrite"):
            return {
                "status": "error",
                "error": f"Platform '{name}' already exists in {ws}. Pass overwrite=true to rebuild it "
                "from the new XSA (then rebuild the apps that use it).",
            }
        try:
            client.delete_component(name=name)
        except Exception:
            pass
        shutil.rmtree(pdir, ignore_errors=True)
    plat = client.create_platform_component(
        name=name, hw_design=a["xsa"], os=a["os"], cpu=a["cpu"], domain_name=domain
    )
    dom = plat.get_domain(name=domain)
    for lib in a.get("libs") or []:
        dom.set_lib(lib_name=lib)
    print("building platform ...", flush=True)
    plat.build()
    xpfm = sorted(pdir.glob("export/**/*.xpfm"))
    header, macros = xparams(pdir, domain)
    return {
        "status": "ok" if xpfm else "error",
        "platform": name,
        "domain": domain,
        "xpfm": str(xpfm[0]) if xpfm else None,
        "xparameters_h": header,
        "xparameters": macros,
        **({} if xpfm else {"error": "The platform build produced no .xpfm; see the log."}),
    }


def do_app(client, ws: Path, a):
    name = a["name"]
    adir = ws / name
    if adir.exists():
        if not a.get("overwrite"):
            return {
                "status": "error",
                "error": f"Application '{name}' already exists. Use build_arm_app to rebuild it (pass "
                "sources there to update files), or overwrite=true to recreate it.",
            }
        try:
            client.delete_component(name=name)
        except Exception:
            pass
        shutil.rmtree(adir, ignore_errors=True)
    xpfm = sorted((ws / a["platform"]).glob("export/**/*.xpfm"))
    if not xpfm:
        return {
            "status": "error",
            "error": f"Platform '{a['platform']}' not found or not built in {ws}.",
        }
    bsp_changes = create_app_fixing_bsp(client, ws, a, str(xpfm[0]))
    src = adir / "src"
    removed = remove_files(src, a.get("remove_files"))
    copied, replaced = copy_sources(src, a.get("sources") or [])
    copied += write_generated(src, a.get("generated"))
    compiled = sync_sources(src, a.get("force_include"))
    return {
        "status": "ok",
        "app": name,
        "src_dir": str(src),
        "compiled_sources": compiled,
        "other_files": sorted(
            p.name for p in src.iterdir() if p.is_file() and p.suffix in {".h", ".hpp"}
        ),  # fmt: skip
        "copied": copied,
        "removed": removed + replaced,
        **({"bsp_settings_applied": bsp_changes} if bsp_changes else {}),
    }


def expected_bsp_settings(message: str):
    """[(lib, param, value)] from Vitis' 'the following library config param values are expected'
    error, e.g. '- lwip220: * lwip220_dhcp: True ... - xiltimer: * XILTIMER_en_interval_timer: True'."""
    if "config param values are expected" not in message:
        return []
    out, lib = [], None
    for m in re.finditer(r"-\s*(\w+):|\*\s*(\w+):\s*([\w.]+)", message.split("are expected", 1)[1]):
        if m.group(1):
            lib = m.group(1)
        elif lib:
            out.append(
                (
                    lib,
                    m.group(2),
                    m.group(3).lower() if m.group(3) in ("True", "False") else m.group(3),
                )
            )
    return out


def create_app_fixing_bsp(client, ws: Path, a, xpfm: str):
    """create_app_component; if the template needs BSP settings (lwIP templates do: DHCP, pbuf
    pool, xiltimer interval timer), apply exactly those, rebuild the platform and retry once."""
    kw = {"name": a["name"], "platform": xpfm, "domain": a["domain"], "template": a["template"]}
    try:
        client.create_app_component(**kw)
        return []
    except Exception as exc:
        settings = expected_bsp_settings(re.sub(r"\x1b\[[0-9;]*m", "", str(exc)))
        if not settings:
            raise
    plat = client.get_component(name=a["platform"])
    dom = plat.get_domain(name=a["domain"])
    for lib, param, value in settings:
        print(f"BSP setting for template {a['template']}: {lib}.{param} = {value}", flush=True)
        dom.set_config(option="lib", param=param, value=value, lib_name=lib)
    print("rebuilding platform ...", flush=True)
    plat.build()
    shutil.rmtree(ws / a["name"], ignore_errors=True)
    client.create_app_component(**kw)
    return [f"{lib}.{param}={value}" for lib, param, value in settings]


def remove_files(src: Path, names):
    removed = []
    for fname in names or []:
        f = src / Path(fname).name
        if f.is_file():
            f.unlink()
            removed.append(f.name)
    return removed


def defines_main(path: Path) -> bool:
    try:
        return bool(_MAIN.search(path.read_text(errors="replace")))
    except OSError:
        return False


def copy_sources(src: Path, files):
    """Copy user files into src/. A user file with main() replaces template files with main()."""
    copied, removed = [], []
    files = [Path(f) for f in files]
    if any(defines_main(f) for f in files):
        names = {f.name for f in files}
        for old in src.iterdir():
            if (
                old.is_file()
                and old.suffix in _COMPILED
                and old.name not in names
                and defines_main(old)
            ):
                old.unlink()
                removed.append(old.name)
    for p in files:
        shutil.copyfile(p, src / p.name)
        copied.append(p.name)
    return copied, removed


def write_generated(src: Path, generated):
    """Files the server generated (e.g. vmcp_compat.h); rewritten on every create/build."""
    names = []
    for extra_name, text in (generated or {}).items():
        (src / Path(extra_name).name).write_text(text)
        names.append(Path(extra_name).name)
    return names


def sync_sources(src: Path, force_include=None):
    """Rewrite USER_COMPILE_SOURCES in UserConfig.cmake from the files really in src/.

    force_include: a header in src/ that gcc includes before every source (-include), so lab code
    written for the old SDK macro names compiles unchanged.
    """
    cfg = src / "UserConfig.cmake"
    files = sorted(p.name for p in src.iterdir() if p.is_file() and p.suffix in _COMPILED)
    if not cfg.is_file():
        return files
    # Templates such as lwip_echo_server list their own files in CMakeLists.txt
    # (collect (PROJECT_LIB_SOURCES x.c)). Drop lines of deleted files there and do not list
    # those files again in USER_COMPILE_SOURCES (they would be compiled twice).
    collected = set()
    lists = src / "CMakeLists.txt"
    if lists.is_file():
        ltext = lists.read_text()
        pat = re.compile(r"^(\s*)collect\s*\(\s*PROJECT_LIB_SOURCES\s+([^\s)]+)\s*\)\s*$", re.M)

        def keep(m):
            if (src / m.group(2)).is_file():
                collected.add(m.group(2))
                return m.group(0)
            return f"{m.group(1)}# removed by vivado-mcp (file deleted): {m.group(0).strip()}"

        new_l = pat.sub(keep, ltext)
        if new_l != ltext:
            lists.write_text(new_l)
    user = [f for f in files if f not in collected]
    text = cfg.read_text()
    block = "set(USER_COMPILE_SOURCES\n" + "".join(f'"{f}"\n' for f in user) + ")"
    new, n = re.subn(
        r"set\(USER_COMPILE_SOURCES\b.*?\)", lambda _m: block, text, count=1, flags=re.S
    )
    if n == 0:
        new = text + "\n" + block + "\n"
    if force_include:
        flags = (
            "set(USER_COMPILE_OTHER_FLAGS -include${CMAKE_SOURCE_DIR}/"
            + Path(force_include).name
            + ")"
        )
        new, n = re.subn(r"set\(USER_COMPILE_OTHER_FLAGS\b[^)]*\)", lambda _m: flags, new, count=1)
        if n == 0:
            new += "\n" + flags + "\n"
    if new != text:
        cfg.write_text(new)
    return files


def do_build(client, ws: Path, a):
    name = a["name"]
    adir = ws / name
    if not adir.exists():
        return {"status": "error", "error": f"Application '{name}' does not exist in {ws}."}
    src = adir / "src"
    removed = remove_files(src, a.get("remove_files"))
    copied, replaced = copy_sources(src, a.get("sources") or [])
    write_generated(src, a.get("generated"))
    compiled = sync_sources(src, a.get("force_include"))
    app = client.get_component(name=name)
    for old_elf in adir.glob("build/*.elf"):
        old_elf.unlink()  # a failed build must not hand back the previous ELF
    print("building application ...", flush=True)
    try:
        app.build()
    except Exception as exc:  # compile errors surface here; the log has the gcc lines
        print(f"BUILD EXCEPTION: {exc}", flush=True)
    elfs = sorted(adir.glob("build/*.elf"))
    out = {
        "status": "ok" if elfs else "error",
        "app": name,
        "elf": str(elfs[0]) if elfs else None,
        "compiled_sources": compiled,
        "copied": copied,
        "removed": removed + replaced,
    }
    if not elfs:
        out["error"] = "Build failed: no .elf produced. See compile_errors."
    return out


if __name__ == "__main__":
    sys.exit(main())
