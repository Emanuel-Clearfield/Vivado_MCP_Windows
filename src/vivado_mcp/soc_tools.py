"""MCP tools for the Zynq SoC flow: PS + PL block design, custom AXI IP, ARM software, UART.

Each tool hides the Vivado Tcl / Vitis Python / XSDB syntax behind plain arguments, so an agent
that does not know Vivado can build a lab-style ZedBoard project:

    create_soc_project -> create_zynq_system -> add_ip_to_design / create_axi_ip -> connect_design
    -> add_constraints -> build_hardware -> hardware_build_status (exports the .xsa)
    -> create_arm_platform -> create_arm_app -> build_arm_app -> uart_monitor(open) -> run_on_arm

Vivado tools run as jobs of the persistent session (same semantics as run_tcl_command).
Vitis and XSDB run as separate processes (ProcessJobs). Every wait is capped at MAX_WAIT so a
call never outlives the MCP client's request timeout; long work returns status "running" plus a
job_id that job_status collects.
"""

from __future__ import annotations

import asyncio
import functools
import os
import tempfile
import time
from pathlib import Path

from vivado_mcp import arm_flow, axi_ip, hardware, reports, soc
from vivado_mcp.arm_flow import ArmFlowError, ProcessJobs, UartMonitor
from vivado_mcp.vivado_native_tcp_session import VivadoNativeTCPError

MAX_WAIT = 240.0  # seconds; MCP clients time out requests after a few minutes
ARM_JOBS = ProcessJobs()
_UARTS: dict[str, UartMonitor] = {}


def clamp_wait(wait: float) -> float:
    return max(0.0, min(float(wait), MAX_WAIT))


def soc_result(job: dict[str, object]) -> dict[str, object]:
    """Turn a Vivado job envelope into a compact tool result."""
    out = dict(job)
    out.pop("command", None)
    console = str(out.pop("console", "") or "")
    for k in ("console_complete", "console_truncated", "code"):
        out.pop(k, None)
    summary = soc.summarize_console(console)
    if "warnings" in summary:
        summary["vivado_warnings"] = summary.pop("warnings")
    status = out.get("status")
    if status == "ok":
        out.update(soc.parse_kv(str(out.pop("result", "") or "")))
        out.update(summary)
    elif status == "error":
        out.pop("result", None)
        out["error"] = hardware.explain_error(out.get("error"))  # type: ignore[arg-type]
        out.update(summary)
    elif status == "running":
        out.pop("result", None)
        out["console_tail"] = console[-1500:]
        out["next"] = (
            f"Still running in Vivado. Collect it with job_status('{out.get('job_id')}', wait=120)."
        )
    return out


def register(mcp, submit_and_wait, get_session) -> None:  # noqa: C901 - one closure per tool
    """Add the SoC / ARM tools to the FastMCP server."""

    async def vivado(script: str, wait: float) -> dict[str, object]:
        return soc_result(await submit_and_wait(script, clamp_wait(wait)))

    def guard(fn):
        """Validation errors become status=error results instead of exceptions."""

        @functools.wraps(fn)  # FastMCP reads the signature and docstring through __wrapped__
        async def wrapper(*args, **kwargs):
            try:
                return await fn(*args, **kwargs)
            except (
                soc.SocError,
                axi_ip.AxiIpError,
                ArmFlowError,
                VivadoNativeTCPError,
                ValueError,
            ) as exc:
                return {"status": "error", "error": str(exc)}

        return mcp.tool()(wrapper)

    def vivado_path() -> str | None:
        try:
            return get_session().vivado_path
        except Exception:  # noqa: BLE001 - only used to find Vitis next to Vivado
            return None

    # ------------------------------------------------------------------ Vivado: project + BD

    @guard
    async def create_soc_project(
        project_dir: str,
        name: str,
        board: str = "zedboard",
        part: str = "",
        language: str = "Verilog",
        overwrite: bool = False,
        wait: float = 120.0,
    ) -> dict[str, object]:
        """Create a Vivado project for a board or a bare FPGA part (closes the open project).

        Any project starts here: a Zynq SoC (then create_zynq_system) or plain HDL on any
        part (then add_sources, add_constraints, build_hardware), e.g. board="" and
        part="xc7a35tcpg236-1" for an Artix-7.

        project_dir  absolute parent folder; the project goes to <project_dir>/<name>.
                     Keep it SHORT (e.g. C:/work): Windows' 260-character path limit breaks IP
                     generation in deep folders.
        name         project name (letters, digits, _).
        board        zedboard (default), zc702, zc706, or a board_part pattern. Installs the
                     board files from the Xilinx board store if they are missing.
        part         a bare part without board files (pass board=""), e.g. xc7z020clg484-1.
        overwrite    delete and recreate an existing project of that name.

        Returns project (.xpr), part, board_part and board_interfaces (names usable in
        add_ip_to_design board_interfaces, e.g. leds_8bits, sws_8bits, btns_5bits).
        Next: create_zynq_system (ARM + IP), or add_sources for an HDL-only design.
        """
        res = await vivado(
            soc.build_create_project(project_dir, name, board, part, language, overwrite), wait
        )
        if res.get("status") == "ok":
            try:
                get_session().set_project(name)  # command history goes to this project's log
            except Exception:  # noqa: BLE001 - logging only
                pass
        return res

    @guard
    async def open_soc_project(project: str, wait: float = 120.0) -> dict[str, object]:
        """Open an existing Vivado project (.xpr), e.g. one built in an earlier session.

        project  absolute path of the .xpr (e.g. "C:/work/zed_soc/zed_soc.xpr").

        Sets up the board files first (a plain open_project in a new session drops the board
        part), saves and closes another open project, opens the block design and returns the
        same overview as get_design_info. Already open: just the overview.
        """
        res = await vivado(soc.build_open_project(project), wait)
        if res.get("status") == "ok":
            try:
                get_session().set_project(Path(project).stem)
            except Exception:  # noqa: BLE001 - logging only
                pass
        return res

    @guard
    async def create_zynq_system(
        design: str = "system",
        ps_peripherals: list[str] | None = None,
        fclk0_mhz: float = 100.0,
        fabric_interrupts: bool = False,
        ps_config: dict[str, object] | None = None,
        wait: float = 120.0,
    ) -> dict[str, object]:
        """Create the block design with the Zynq ARM processing system (PS7), board preset applied.

        ps_peripherals  the PS (MIO) peripherals to KEEP enabled; all others are turned off.
                        Names: ENET0 ENET1 UART0 UART1 USB0 USB1 SD0 SD1 QSPI I2C0 I2C1 SPI0
                        SPI1 CAN0 CAN1 TTC0 TTC1 WDT. Omit to keep the board preset.
                        Lab example: ["ENET0", "UART1"] (Ethernet + the ZedBoard USB-UART).
                        Keep UART1 on a ZedBoard or printf output goes nowhere.
        fclk0_mhz       PL clock FCLK_CLK0 (default 100 MHz) that clocks the AXI peripherals.
        fabric_interrupts  enable IRQ_F2P (PL -> ARM interrupts).
        ps_config       extra raw PS7 CONFIG.* properties, e.g. {"PCW_USE_S_AXI_HP0": 1}.

        DDR and FIXED_IO are made external automatically. Next: add_ip_to_design / create_axi_ip.
        """
        return await vivado(
            soc.build_create_zynq_system(
                design, ps_peripherals, fclk0_mhz, fabric_interrupts, ps_config
            ),
            wait,
        )

    @guard
    async def configure_ps(
        ps_peripherals: list[str] | None = None,
        fclk0_mhz: float | None = None,
        fabric_interrupts: bool | None = None,
        ps_config: dict[str, object] | None = None,
        design: str = "",
        wait: float = 120.0,
    ) -> dict[str, object]:
        """Change the Zynq PS (ARM side) of an existing block design. Only what you pass changes.

        ps_peripherals     the full list of PS peripherals to keep enabled (others are turned
                           off), e.g. ["ENET0", "UART1", "TTC0"] to add the TTC0 timer lwIP needs.
        fclk0_mhz          PL clock FCLK_CLK0.
        fabric_interrupts  true/false: IRQ_F2P (PL -> ARM interrupts).
        ps_config          raw PS7 parameters, e.g. {"PCW_USE_S_AXI_HP0": 1}; names from
                           get_design_info(cell="processing_system7_0", config_filter="*HP0*").

        Then rebuild: build_hardware, create_arm_platform(overwrite=true), build_arm_app.
        """
        return await vivado(
            soc.build_configure_ps(ps_peripherals, fclk0_mhz, fabric_interrupts, ps_config, design),
            wait,
        )

    @guard
    async def modify_design(
        set_config: dict[str, dict[str, object]] | None = None,
        remove: list[str] | None = None,
        design: str = "",
        wait: float = 120.0,
    ) -> dict[str, object]:
        """Change or delete what is already in the block design.

        set_config  {cell: {parameter: value}} for existing cells, e.g.
                    {"oled_ctrl": {"C_GPIO_WIDTH": 6}}. Names as in get_design_info(cell=...)'s
                    ip_config (no CONFIG. prefix). Returns the values read back (changed).
                    A value Vivado does not take (disabled parameter, e.g. fixed by a board
                    interface) is an error; the message says how to unlock it (e.g. add
                    "GPIO_BOARD_INTERFACE": "Custom" to the same config).
        remove      cells or external ports to delete, e.g. ["axi_gpio_1", "leds_0"]. A
                    removed cell takes the external ports that were connected only to it;
                    nets left dangling are deleted (the pin can then be made external again
                    with connect_design) and unused AXI interconnect ports at the end are
                    dropped.
        All or nothing: on any error the block design is restored to its state before the
        call (the error ends with "Block design unchanged"). The Zynq PS is changed with
        configure_ps, never here. Returns the new address map.
        """
        return await vivado(soc.build_modify_design(set_config, remove, design), wait)

    @guard
    async def add_ip_to_design(
        ip: str,
        instance: str = "",
        config: dict[str, object] | None = None,
        board_interfaces: dict[str, str] | None = None,
        connect_axi: bool = True,
        external: list[str] | None = None,
        external_names: dict[str, str] | None = None,
        ip_repo: str = "",
        design: str = "",
        wait: float = 180.0,
    ) -> dict[str, object]:
        """Add an IP to the block design and wire it to the ARM over AXI (connection automation).

        ip              IP name, VLNV or unique part of it: axi_gpio, axi_timer, my_keypad,
                        xilinx.com:ip:axi_uartlite:2.0 ...
        instance        cell name (default <ip>_0). Lab: "led_sws" for the LED/switch GPIO.
                        The name becomes the C macro XPAR_<INSTANCE>_BASEADDR.
        config          IP parameters without the CONFIG. prefix, e.g. {"C_GPIO_WIDTH": 8}.
        board_interfaces  connect IP interface pins to board resources (pins + constraints are
                        then automatic, no XDC needed), e.g. AXI GPIO:
                        {"GPIO": "leds_8bits", "GPIO2": "sws_8bits"}. GPIO2 is enabled itself.
        connect_axi     connect the IP's AXI slave to the PS (M_AXI_GP0), with interconnect,
                        clock and reset, and assign an address (default true).
        external        pins to make external (top-level ports), e.g. ["Row", "Col"] or
                        interface pins. They then need LOC constraints (add_constraints).
        external_names  rename the external ports: {"Row": "row_pins"}.
        ip_repo         folder with custom/third-party IP (e.g. the lab's ZedboardOLED repo);
                        added to the project's IP catalog first.

        All or nothing: a config name the IP does not have, a value Vivado does not take, or
        a failing connection is an error, and the block design is restored to its state
        before the call (no half-added cell). Returns cell, vlnv, pins (interface/ports),
        externals and address_map.
        """
        return await vivado(
            soc.build_add_ip(
                ip,
                instance,
                config,
                board_interfaces,
                connect_axi,
                external,
                external_names,
                ip_repo,
                design,
            ),
            wait,
        )

    @guard
    async def connect_design(
        connections: list[list[str]] | None = None,
        external: list[str] | None = None,
        external_names: dict[str, str] | None = None,
        design: str = "",
        wait: float = 60.0,
    ) -> dict[str, object]:
        """Make manual connections and external ports in the block design.

        connections     list of [from, to] pairs: "cell/pin" or a top-level port name, e.g.
                        [["my_timer_0/irq", "processing_system7_0/IRQ_F2P"]]. Interface pins
                        connect to interface pins; plain pins join the existing net.
        external        pins to make external, as "cell/pin" (e.g. "zed_oled_0/DC").
        external_names  {"cell/pin": "port_name"} to rename the new ports.
        """
        return await vivado(soc.build_connect(connections, external, external_names, design), wait)

    @guard
    async def create_axi_ip(
        name: str,
        hdl_files: list[str],
        top_module: str,
        connections: dict[str, str] | None = None,
        ip_repo: str = "",
        num_regs: int = 4,
        version: str = "1.0",
        vendor: str = "user.org",
        description: str = "",
        parameters: dict[str, object] | None = None,
        port_widths: dict[str, int] | None = None,
        add_to_design: bool = True,
        instance: str = "",
        external: list[str] | None = None,
        external_names: dict[str, str] | None = None,
        wait: float = 180.0,
    ) -> dict[str, object]:
        """Turn your Verilog/SystemVerilog/VHDL module into an AXI4-Lite IP the ARM can read/write.

        Generates the AXI slave wrapper (no Tcl, no IP wizard), packages it into ip_repo and
        (add_to_design) adds it to the block design, connected to the PS.

        name         IP name, lowercase (e.g. "keypad"); C macro XPAR_<INSTANCE>_BASEADDR.
        hdl_files    absolute paths of the HDL files; top_module is the module to wrap.
        connections  map each port of top_module to:
                       "clk" / "resetn" / "reset"   AXI clock, active-low / active-high reset
                                                    (ports named clk, rst_n, reset ... are mapped
                                                    automatically)
                       "reg0", "reg1[3:0]" ...      a 32-bit register (a module INPUT is written
                                                    by the ARM, a module OUTPUT is read by it)
                       "reg2_wr" / "reg2_rd"        1-cycle pulse when the ARM writes/reads reg2
                       "external"                   a top-level pin (needs an XDC LOC)
                       "const:0" / "open"           tie off / leave unconnected
                     Lab keypad: {"Row": "external", "Col": "external", "key": "reg0",
                     "released": "reg1"}. Every non-clock/reset port must be listed.
        ip_repo      absolute folder for the packaged IP (default <project>/../ip_repo).
        num_regs     4, 8, 16, 32 or 64 registers (byte offsets 0, 4, 8, ...).
        parameters   values for top_module's parameters, port_widths for widths the parser
                     cannot compute.
        instance     cell name (default <name>_0); external: pins of the cell to make
                     external (default: all ports mapped to "external").
        external_names  top-level port names; default: the HDL port name (e.g. "leds",
                     not Vivado's "leds_0"). Use these names in the .xdc.

        Returns register_map, the C header (sw/<name>_regs.h with <NAME>_<PORT>_OFFSET macros;
        pass it to create_arm_app sources), cell and address_map. Re-running with changed HDL
        repackages the IP and upgrades the cell in the design.
        """
        if not ip_repo:
            info = soc_result(await submit_and_wait(soc._script(
                "set p [::vmcp::need_project]\n::vmcp::kv dir [get_property DIRECTORY $p]"
            ), 30))  # fmt: skip
            if info.get("status") != "ok":
                return {"status": "error", "error": "Give ip_repo, or open/create a project first."}
            ip_repo = str(Path(str(info["dir"])).parent / "ip_repo")
        prepared = axi_ip.prepare_ip(
            name,
            hdl_files,
            top_module,
            connections,
            ip_repo,
            num_regs,
            version,
            parameters,
            port_widths,
        )
        ip_dir = prepared.ip_dir.as_posix()
        pkg = soc_result(await submit_and_wait(
            soc.build_package_ip(
                ip_dir, prepared.name, f"{prepared.name}_v1_0", vendor, "user", version,
                description or f"{prepared.name} (AXI4-Lite, generated by vivado-mcp)",
                Path(ip_repo).as_posix(), True,
            ),
            clamp_wait(wait),
        ))  # fmt: skip
        reg_map = {
            p.name: t
            for p, t in ((p, prepared.connections.get(p.name)) for p in prepared.ports)
            if t
        }
        out: dict[str, object] = {
            **pkg,
            "ip_dir": ip_dir,
            "header": prepared.header.as_posix(),
            "register_map": reg_map,
            "ports": [f"{p.direction} {p.name}[{p.width}]" for p in prepared.ports],
        }
        if pkg.get("status") != "ok" or not add_to_design:
            return out
        instance = instance or f"{prepared.name}_0"  # fixed name: a re-run upgrades, not duplicates
        ext = (
            external
            if external is not None
            else [p for p, t in prepared.connections.items() if t == "external"]
        )
        # Ports keep the HDL name (Vivado alone would call them <port>_0), so the .xdc uses
        # the names the user wrote in the HDL.
        names = {pin: pin for pin in ext}
        names.update(external_names or {})
        added = soc_result(await submit_and_wait(
            soc.build_add_ip(str(pkg.get("vlnv") or prepared.name), instance, None, None, True, ext, names, "", ""),
            clamp_wait(wait),
        ))  # fmt: skip
        if added.get("status") == "error" and "already exists" in str(added.get("error")):
            out["note"] = (
                "The cell already exists in the design; it was upgraded to the new IP version."
            )
            return out
        out["add_to_design"] = added
        if added.get("status") != "ok":
            out["status"] = added.get("status")
            out["error"] = added.get("error")
            out["job_id"] = added.get("job_id")
        return out

    @guard
    async def add_sources(
        files: list[str] | None = None, kind: str = "design", top: str = "", wait: float = 60.0
    ) -> dict[str, object]:
        """Add Verilog/SystemVerilog/VHDL files to the project and/or set the top module.

        files  absolute paths. They are used IN PLACE (not copied): edit the file and build
               again. Adding a file twice is harmless.
        kind   design (synthesised) or sim (testbenches, used by run_simulation).
        top    the top module of that file set, e.g. "counter" for design, "tb_counter" for sim.

        For an HDL-only design (no ARM): create_soc_project -> add_sources(files, top=...)
        -> add_constraints -> build_hardware -> hardware_build_status -> program_device.
        Constraints (.xdc) go through add_constraints. Your HDL as an AXI peripheral of the
        ARM: create_axi_ip instead.
        """
        return await vivado(soc.build_add_sources(files or [], kind, top), wait)

    @guard
    async def add_constraints(
        files: list[str], replace_existing: bool = False, wait: float = 60.0
    ) -> dict[str, object]:
        """Add .xdc constraint files (pin locations / I/O standards) to the project.

        files             absolute paths; they are copied into the project.
        replace_existing  remove the project's current .xdc files first (lab Part B: replace
                          part1.xdc with part2.xdc).

        Returns the constraint files and top_level_ports: the top-level ports (block-design
        wrapper, or the HDL top module of an HDL-only project, which is elaborated for this,
        ~10-30 s) with the exact names the .xdc must use (case-sensitive) and whether they are
        covered ("ok",
        "no PACKAGE_PIN", "board interface" = pins come from the board files). An interface
        with tri-state pins (SPI, IIC, GPIO with inputs+outputs) becomes <port>_io ports, and
        EVERY such port needs a pin, also the unused ones (e.g. SPI io1/ss: put them on a free
        Pmod pin). unconstrained_ports lists what is still missing; build_hardware refuses to
        start while it is not empty.
        """
        return await vivado(soc.build_add_constraints(files, replace_existing), wait)

    @guard
    async def get_design_info(
        design: str = "", cell: str = "", config_filter: str = "", wait: float = 60.0
    ) -> dict[str, object]:
        """Show the project and block design: part, board, cells (with pins), external ports,
        top_level_ports (wrapper port names + pin-constraint status), address map (base
        addresses the ARM uses), constraint files, IP repos, run states, XSAs.
        Read-only. Use it to see what exists before changing the design.

        cell           also list that cell's IP parameters (ip_config, "C_GPIO_WIDTH=4"), e.g.
                       to check what add_ip_to_design(config=...) set.
        config_filter  glob on the parameter names, e.g. "*WIDTH*" (the PS7 has ~1000).
        """
        return await vivado(soc.build_design_info(design, cell, config_filter), wait)

    @guard
    async def build_hardware(
        design: str = "",
        jobs: int = 4,
        check_pins: bool = True,
        top: str = "",
        wait: float = 120.0,
    ) -> dict[str, object]:
        """Validate the block design, create the HDL wrapper and START synthesis +
        implementation + bitstream (runs in the background, ~5-15 min for a small design).

        Returns at once with launched=impl_1. Then call hardware_build_status(wait=240)
        until state is done (it also exports the .xsa for the ARM software) or failed.
        Validation errors (unconnected pins, address problems) come back here as errors.
        Also refuses to start while a top-level port has no PACKAGE_PIN/IOSTANDARD in the
        .xdc files (the build would fail after minutes in placement); check_pins=false skips
        that check.

        HDL-only project (no block design): builds the top set by add_sources (or top=...);
        there is no .xsa then, load the bitstream with program_device. A project WITH a block
        design whose top is your own HDL module: pass top=<module>.
        Afterwards: get_build_report() for utilization, timing and power.
        """
        return await vivado(soc.build_launch_build(design, jobs, check_pins, top), wait)

    @guard
    async def hardware_build_status(
        wait: float = 0.0, export_xsa: bool = True, xsa_path: str = ""
    ) -> dict[str, object]:
        """Progress of the build started by build_hardware; exports the hardware (.xsa) when done.

        wait  seconds to keep polling while the build is running (max 240). Call again with
              wait=240 while state is "running".
        state running | done | failed. failed: log_errors has the ERROR lines of the run log
              (typical: unconstrained ports -> add PACKAGE_PIN/IOSTANDARD in an .xdc).
        done: wns/whs (timing; WNS < 0 means timing failed), run_warning_count /
              run_critical_count / run_critical_warnings (from the synthesis and
              implementation logs), bitstream, xsa (the hardware
              description incl. bitstream, field exported_xsa: input of create_arm_platform
              and run_on_arm).
        """
        start = time.monotonic()
        deadline = start + clamp_wait(wait)
        polls = 0
        while True:
            res = await vivado(soc.build_build_status(export_xsa, xsa_path), 120)
            polls += 1
            # duration_ms would be the last query only and looks like "did not wait".
            res.pop("duration_ms", None)
            res["waited_s"] = round(time.monotonic() - start, 1)
            res["polls"] = polls
            if res.get("status") != "ok" or res.get("state") != "running":
                return res
            left = deadline - time.monotonic()
            if left <= 0:
                res["next"] = "Build still running. Call hardware_build_status(wait=240) again."
                return res
            await asyncio.sleep(min(20.0, left))

    @guard
    async def get_build_report(kind: str = "summary", wait: float = 60.0) -> dict[str, object]:
        """Results of the last build, read from the report files the runs wrote (instant).

        kind  summary (default: key numbers of all below), utilization (LUTs, registers,
              BRAM, DSP, IOB, clocks), timing (WNS/TNS/WHS, verdict, clocks), power (total,
              dynamic, static, junction temperature) or drc (rule violations).
        Returns report_files too; read_project_artifact shows a whole report if needed.
        """
        res = await vivado(soc.build_run_dirs(), wait)
        if res.get("status") != "ok":
            return res
        dirs = list(res.get("run_dirs") or [])
        try:
            out = await asyncio.to_thread(reports.build_report, dirs, kind)
        except reports.ReportError as exc:
            return {"status": "error", "error": str(exc), "runs": res.get("runs")}
        return {"status": "ok", "runs": res.get("runs"), **out}

    # ------------------------------------------------------------------ ARM: Vitis

    async def start_vitis(kind: str, args: dict, wait: float) -> dict[str, object]:
        vitis = arm_flow.find_tool("vitis", vivado_path())
        Path(args["workspace"]).mkdir(parents=True, exist_ok=True)  # also the process cwd
        args_file = arm_flow.vitis_args_file(args)
        job = ARM_JOBS.start(
            kind, "vitis", arm_flow.vitis_command(vitis),
            env={"VMCP_VITIS_ARGS": str(args_file)}, cwd=args["workspace"], cleanup=[args_file],
        )  # fmt: skip
        return await asyncio.to_thread(ARM_JOBS.wait, job, clamp_wait(wait))

    @guard
    async def create_arm_platform(
        workspace: str,
        xsa: str,
        name: str = "zed_platform",
        os: str = "standalone",  # noqa: A002 - tool argument name seen by the agent
        cpu: str = "ps7_cortexa9_0",
        libs: list[str] | None = None,
        overwrite: bool = False,
        wait: float = 180.0,
    ) -> dict[str, object]:
        """Create and build the Vitis platform (BSP) for the ARM from the hardware .xsa (~70 s).

        workspace  absolute Vitis workspace folder (short path, created if missing). Do not
                   have the Vitis IDE open on the same workspace.
        xsa        the .xsa from hardware_build_status.
        os         standalone (bare metal, default) or freertos.
        libs       BSP libraries, e.g. ["lwip220"] for TCP/IP (lab Part B), "xilffs" (SD/FAT).
        overwrite  rebuild after the hardware changed (new XSA); rebuild the apps afterwards.

        Returns xpfm and xparameters: the XPAR_<INSTANCE>_BASEADDR macros C code uses.
        Long: may return status "running" -> job_status(job_id, wait=120).
        """
        args = arm_flow.platform_args(workspace, xsa, name, os, cpu, libs, overwrite)
        return await start_vitis("platform", args, wait)

    @guard
    async def create_arm_app(
        workspace: str,
        name: str,
        platform: str = "zed_platform",
        template: str = "hello_world",
        sources: list[str] | None = None,
        remove_files: list[str] | None = None,
        overwrite: bool = False,
        wait: float = 180.0,
    ) -> dict[str, object]:
        """Create an ARM application from a template and put your C files in it (~30 s).

        template      hello_world, empty_application, lwip_echo_server (needs lwip220 in the
                      platform), freertos_hello_world, peripheral_tests, memory_tests, ...
        sources       absolute paths of your .c/.h files, copied into the app. A file with
                      main() replaces the template's main file (e.g. part1.c replaces
                      helloworld.c). Lab Part B: template lwip_echo_server, sources [main.c],
                      remove_files ["echo.c"].
        remove_files  template files to delete (by file name).

        Old SDK macro names (XPAR_<X>_DEVICE_ID, XPAR_<IP>_S00_AXI_BASEADDR,
        XPAR_PS7_GPIO_0_DEVICE_ID) keep working: a generated vmcp_compat.h maps them to the new
        XPAR_<X>_BASEADDR names and is force-included. Then call build_arm_app.
        """
        args = arm_flow.app_args(
            workspace, name, platform, template, sources, remove_files, overwrite
        )
        return await start_vitis("app", args, wait)

    @guard
    async def build_arm_app(
        workspace: str,
        name: str,
        sources: list[str] | None = None,
        remove_files: list[str] | None = None,
        wait: float = 180.0,
    ) -> dict[str, object]:
        """Compile the ARM application (~25 s). Pass sources again to update changed files.

        ok: elf = the program for run_on_arm. error: compile_errors lists 'file:line: error: ...'
        (fix the C file and call build_arm_app again with sources=[that file]).
        """
        return await start_vitis(
            "build", arm_flow.build_args(workspace, name, sources, remove_files), wait
        )

    # ------------------------------------------------------------------ ARM: XSDB (JTAG)

    async def start_xsdb(
        kind: str, script: str, wait: float, cleanup: list[Path], post=None
    ) -> dict[str, object]:
        xsdb = arm_flow.find_tool("xsdb", vivado_path())
        fd, path = tempfile.mkstemp(prefix="vmcp_xsdb_", suffix=".tcl")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(script)
        cmd = (["cmd", "/d", "/c", "call", xsdb] if os.name == "nt" else [xsdb]) + [path]
        job = ARM_JOBS.start(kind, "xsdb", cmd, cleanup=[Path(path), *cleanup], post=post)
        return await asyncio.to_thread(ARM_JOBS.wait, job, clamp_wait(wait))

    async def hw_server(url: str) -> str:
        return await asyncio.to_thread(arm_flow.ensure_hw_server, url, vivado_path())

    @guard
    async def run_on_arm(
        elf: str,
        xsa: str = "",
        program_fpga: bool = True,
        reset: bool = True,
        run: bool = True,
        uart_port: str = "",
        uart_baud: int = 115200,
        cpu: int = 0,
        hw_server_url: str = hardware.DEFAULT_HW_SERVER,
        wait: float = 120.0,
    ) -> dict[str, object]:
        """Load and start a program on the ZedBoard ARM over JTAG (like Vitis "Run").

        elf           the .elf from build_arm_app.
        xsa           the hardware .xsa (default: none). Needed to program the FPGA bitstream
                      and to initialise the PS (clocks, DDR) with ps7_init. Without it the
                      board must already be initialised.
        program_fpga  load the bitstream from the xsa first (default true).
        reset         system reset before loading (default true).
        run           start the program (false: stop at the entry point).
        uart_port     e.g. "COM5": open the UART monitor BEFORE starting, so the program's
                      first prints are captured. Read them with uart_monitor(action="read").
                      Also opens the user's live UART window; pass `tell_user` on to the user.

        Needs the board on JTAG (PROG USB), powered, boot jumpers on JTAG. Overwrites the FPGA
        and the ARM's memory (volatile, nothing is flashed).
        """
        elf_p = arm_flow.abs_file(elf, "elf", (".elf",))
        _LAST_ELF["path"] = elf_p  # arm_state / arm_memory name symbols from it
        bit = init = None
        cleanup: list[Path] = []
        if xsa:
            tmp, bit, init = arm_flow.unpack_xsa(arm_flow.abs_file(xsa, "xsa", (".xsa",)))
            cleanup.append(tmp)
            if program_fpga and not bit:
                return {
                    "status": "error",
                    "error": "The XSA contains no bitstream. Export it with the bitstream (hardware_build_status does).",
                }
        server = await hw_server(hw_server_url)
        uart = None
        if uart_port:
            uart = await uart_monitor("open", uart_port, uart_baud)
            mon = _UARTS.get(uart_port.upper() if os.name == "nt" else uart_port)
            if mon is not None:
                # A fresh handle before the board is reset: a COM handle can stall without
                # an error, and the new program's banner must be captured.
                if not uart.get("opened"):
                    await asyncio.to_thread(mon.reopen, "run_on_arm")
                # A restarted program's banner must not vanish as a "repeat".
                mon.mark(f"run_on_arm: starting {elf_p.name}")
        script = arm_flow.build_run_script(
            elf_p, bit if program_fpga else None, init, hw_server_url, int(cpu), reset, run
        )
        out = await start_xsdb("run", script, wait, cleanup)
        out["hw_server"] = server
        if uart is not None:
            out["uart"] = uart
            if uart.get("tell_user"):
                out["tell_user"] = uart["tell_user"]
        return out

    @guard
    async def arm_memory(
        address: str = "",
        count: int = 0,
        write: list[str] | None = None,
        symbol: str = "",
        elf: str = "",
        cpu: int = 0,
        hw_server_url: str = hardware.DEFAULT_HW_SERVER,
        wait: float = 60.0,
    ) -> dict[str, object]:
        """Read (and optionally first write) 32-bit words over JTAG while the program runs.

        address  e.g. "0x40000000" (XPAR_<IP>_BASEADDR) + 4*register: test a custom IP
                 register without writing C.
        symbol   OR a global/static C variable of the program, e.g. "press_count": its
                 address (and size) come from the ELF. elf: default the one run_on_arm loaded.
        write    words written first, e.g. ["0x1", "255"].
        count    words to read (max 256); default 1, or the whole variable for a symbol.
        Reading an address with no peripheral can hang the bus.
        """
        sym_note: dict[str, object] = {}
        if symbol:
            elf_p = _elf_for(elf)
            addr, size = await asyncio.to_thread(
                arm_flow.symbol_address, elf_p, symbol.strip(), vivado_path()
            )
            sym_note = {"symbol": symbol.strip(), "symbol_address": f"0x{addr:08X}",
                        "symbol_size": size, "elf": str(elf_p)}  # fmt: skip
            if not count:
                count = max(1, min((size + 3) // 4, 256))
        elif address:
            addr = int(str(address), 0)
        else:
            raise ValueError('give address (e.g. "0x41200000") or symbol (e.g. "press_count")')
        if addr % 4 or not 0 <= addr <= 0xFFFFFFFF:
            raise ValueError(
                f"address 0x{addr:X} must be 32-bit and word-aligned (a char/short variable:"
                " read the word that contains it, address & ~3)"
            )
        count = max(1, min(int(count or 1), 256))
        words = [int(str(w), 0) for w in (write or [])]
        await hw_server(hw_server_url)
        post = (lambda r: {**r, **sym_note}) if sym_note else None
        return await start_xsdb(
            "mem", arm_flow.build_mem_script(hw_server_url, addr, count, words, int(cpu)), wait,
            [], post,
        )

    @guard
    async def arm_state(
        action: str = "status",
        elf: str = "",
        cpu: int = 0,
        hw_server_url: str = hardware.DEFAULT_HW_SERVER,
        wait: float = 60.0,
    ) -> dict[str, object]:
        """Inspect or control the ARM core: action status | stop | continue.

        Returns state (Running / Stopped + reason), pc and a backtrace, with function names
        and file:line (pc_symbol, backtrace_symbols) from the ELF (default: the one run_on_arm
        loaded; or pass elf). Use it when the program seems hung (stuck in a loop, a data
        abort, waiting on a peripheral). A running core is not stopped by status: pc is then
        a snapshot; action="stop" gives a stable backtrace (continue resumes).
        """
        action = action.strip().lower()
        if action not in ("status", "stop", "continue"):
            raise ValueError("action must be status, stop or continue")
        elf_p = _elf_for(elf, required=False)
        vp = vivado_path()
        post = (lambda r: arm_flow.annotate_state(r, elf_p, vp)) if elf_p else None
        await hw_server(hw_server_url)
        return await start_xsdb(
            "state", arm_flow.build_state_script(hw_server_url, int(cpu), action), wait, [], post
        )

    # ------------------------------------------------------------------ pins

    @guard
    async def pin_info(
        pins: list[str], part: str = "", board_part: str = "", wait: float = 120.0
    ) -> dict[str, object]:
        """I/O bank and voltage of FPGA pins, for writing .xdc constraints (IOSTANDARD).

        pins        package pins ("F22"), board pin names ("sws_8bits_tri_i_0") or a whole
                    board interface ("sws_8bits", "leds_8bits").
        part, board_part  default: those of the open project.
        Returns per pin: bank, bank_type (HR/HP), function, and from the board files the
        board's name for it and its IOSTANDARD; per bank: the IOSTANDARDs the board files use
        and the resulting voltage_v. All pins of a bank must use IOSTANDARDs of that voltage.
        The first call for a part takes ~15 s (Vivado reads the device once; then cached).
        Does not touch the open project or design.
        """
        if not part or not board_part:
            r = await vivado(
                soc._script(
                    "set p [::vmcp::need_project]\n::vmcp::kv part [get_property PART $p]\n"
                    "::vmcp::kv board_part [get_property board_part $p]\n"
                ),
                min(wait, 60),
            )
            if r.get("status") != "ok":
                return r
            part = part or str(r.get("part") or "")
            board_part = board_part or str(r.get("board_part") or "")
        from vivado_mcp import pins as pins_mod  # noqa: PLC0415

        try:
            out = await asyncio.to_thread(pins_mod.pin_info, list(pins), part, board_part, vivado_path())
        except pins_mod.PinError as exc:
            return {"status": "error", "error": str(exc)}
        return {"status": "ok", **out}

    # ------------------------------------------------------------------ UART

    @guard
    async def uart_monitor(
        action: str = "read",
        port: str = "",
        baud: int = 115200,
        max_lines: int = 50,
        text: str = "",
        only_new: bool = True,
        viewer: bool = True,
    ) -> dict[str, object]:
        """The board's serial console (printf / xil_printf output), safe against print floods.

        action  list   serial ports (the ZedBoard USB-UART is a Cypress chip:
                       likely_zedboard_uart=True)
                open   start capturing `port` in the background (115200 8N1 default)
                read   the lines received since the last read (max_lines, newest kept).
                       A line printed again and again is shown once with "[repeated N times]";
                       a warning tells you when the program prints too fast.
                write  send `text` to the program (add "\\r\\n" yourself if it expects a line)
                close  stop capturing and free the port (needed before another terminal opens it)

        Capture runs continuously into a bounded buffer, so a program that prints in a loop
        cannot block or overflow anything. Still, print only on changes (key press, new value),
        not on every loop iteration.

        Live view for the user: open (with viewer=true, the default) opens a terminal window
        on the user's screen that shows the board's output live, once per port (it is
        reopened by the next open if the user closed it). Every received line also goes,
        timestamped, to `live_log`. ALWAYS pass the result's `tell_user` sentence on to the
        user. The user must not open the COM port in another serial terminal: only one
        program can open it and this server holds it. viewer=false skips the window (also:
        env VIVADO_MCP_UART_VIEWER=0).
        """
        action = action.strip().lower()
        if action == "list":
            return {"status": "ok", "ports": await asyncio.to_thread(arm_flow.list_serial_ports),
                    "open": sorted(_UARTS)}  # fmt: skip
        if not port:
            if len(_UARTS) == 1:
                port = next(iter(_UARTS))
            elif action == "open":
                raise ValueError("give port, e.g. COM5 (see uart_monitor(action='list'))")
            else:
                raise ValueError(f"give port; open ports: {sorted(_UARTS) or 'none'}")
        key = port.upper() if os.name == "nt" else port
        mon = _UARTS.get(key)
        if action == "open":
            if mon is not None:
                if mon.baud == int(baud):
                    info = await asyncio.to_thread(live_info, mon, viewer)
                    return {"status": "ok", "port": key, "note": "already open", **info}
                mon.close()
            mon = await asyncio.to_thread(UartMonitor, port, int(baud))
            _UARTS[key] = mon
            info = await asyncio.to_thread(live_info, mon, viewer)
            return {"status": "ok", "port": key, "baud": int(baud), "opened": True, **info}
        if mon is None:
            raise ValueError(
                f"{port} is not open. Call uart_monitor(action='open', port='{port}') first."
            )
        if action == "read":
            return {"status": "ok", **mon.read(max(1, min(int(max_lines), 500)), only_new)}
        if action == "write":
            if not text:
                raise ValueError("write needs text")
            return {"status": "ok", "port": key, "bytes_written": mon.write(text)}
        if action == "close":
            mon.close()
            del _UARTS[key]
            return {"status": "ok", "port": key, "closed": True}
        raise ValueError("action must be list, open, read, write or close")


_LAST_ELF: dict[str, Path] = {}


def _elf_for(elf: str, required: bool = True) -> Path | None:
    """The ELF for symbol names: the given one, else the last one run_on_arm loaded."""
    if elf:
        return arm_flow.abs_file(elf, "elf", (".elf",))
    last = _LAST_ELF.get("path")
    if last is not None and last.is_file():
        return last
    if required:
        raise ValueError("no ELF known yet: pass elf=<path to the .elf> (or run_on_arm first)")
    return None


def live_info(mon: UartMonitor, viewer: bool = False) -> dict[str, object]:
    """Where the user can watch this port's output live; optionally open the viewer window."""
    if mon.live is None:
        return {"live_log": None, "note_live": "Live log file could not be created."}
    path = mon.live.path
    cmd = arm_flow.live_view_command(path)
    out: dict[str, object] = {"live_log": str(path), "watch_command": cmd}
    state = arm_flow.open_viewer(mon.port, path) if viewer else "not_requested"
    out["viewer_window"] = state
    if state in ("opened", "already_open"):
        out["tell_user"] = (
            f"The board's UART output ({mon.port}) is shown live in the terminal window titled "
            f"'UART {mon.port} (live)'. If you closed it, run: {cmd}"
        )
    else:
        out["tell_user"] = f"To watch the board's UART output ({mon.port}) live, run in a terminal: {cmd}"
    if mon.live.paused:
        out["live_log_paused"] = True
    return out


def arm_job_status(job_id: str, wait: float) -> dict[str, object] | None:
    """job_status for Vitis/XSDB jobs; None when the id is not one of ours."""
    if not job_id or not ARM_JOBS.owns(job_id):
        return None
    job = ARM_JOBS.get(job_id)
    assert job is not None
    return ARM_JOBS.wait(job, clamp_wait(wait))
