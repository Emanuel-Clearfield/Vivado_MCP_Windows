"""New design tools (add_sources, configure_ps, modify_design, HDL build) and report parsing."""
# ruff: noqa: E501  (the report excerpts below are verbatim Vivado output)

import asyncio

import pytest

from vivado_mcp import reports, soc

# Excerpts of Vivado 2025.2 report files (zed_soc build, impl_1).
UTIL = """\
1. Slice Logic
--------------

+----------------------------+------+-------+------------+-----------+-------+
|          Site Type         | Used | Fixed | Prohibited | Available | Util% |
+----------------------------+------+-------+------------+-----------+-------+
| Slice LUTs                 | 1252 |     0 |          0 |     53200 |  2.35 |
|   LUT as Logic             | 1178 |     0 |          0 |     53200 |  2.21 |
| Slice Registers            | 1819 |     0 |          0 |    106400 |  1.71 |
| F7 Muxes                   |    0 |     0 |          0 |     26600 |  0.00 |
+----------------------------+------+-------+------------+-----------+-------+
* Warning! LUT value is adjusted to account for LUT combining.

5. IO and GT Specific
---------------------

+-----------------------------+------+-------+------------+-----------+--------+
|          Site Type          | Used | Fixed | Prohibited | Available |  Util% |
+-----------------------------+------+-------+------------+-----------+--------+
| Bonded IOB                  |   29 |    29 |          0 |       200 |  14.50 |
+-----------------------------+------+-------+------------+-----------+--------+
"""

TIMING = """\
| Design Timing Summary
| ---------------------
------------------------------------------------------------------------------------------------

    WNS(ns)      TNS(ns)  TNS Failing Endpoints  TNS Total Endpoints      WHS(ns)      THS(ns)  THS Failing Endpoints  THS Total Endpoints     WPWS(ns)     TPWS(ns)  TPWS Failing Endpoints  TPWS Total Endpoints
    -------      -------  ---------------------  -------------------      -------      -------  ---------------------  -------------------     --------     --------  ----------------------  --------------------
      0.951        0.000                      0                 3960        0.034        0.000                      0                 3960        3.750        0.000                       0                  1913


All user specified timing constraints are met.


------------------------------------------------------------------------------------------------
| Clock Summary
| -------------
------------------------------------------------------------------------------------------------

Clock       Waveform(ns)       Period(ns)      Frequency(MHz)
-----       ------------       ----------      --------------
clk_fpga_0  {0.000 5.000}      10.000          100.000

"""

POWER = """\
1. Summary
1.1 On-Chip Components

1. Summary
----------

+--------------------------+--------------+
| Total On-Chip Power (W)  | 1.688        |
| Dynamic (W)              | 1.543        |
| Device Static (W)        | 0.145        |
| Junction Temperature (C) | 44.5         |
+--------------------------+--------------+
"""

DRC = """\
+-----------+----------+-------------------+--------+
| Rule      | Severity | Description       | Checks |
+-----------+----------+-------------------+--------+
| RTSTAT-10 | Warning  | No routable loads | 1      |
+-----------+----------+-------------------+--------+
"""


def test_report_parsers():
    util = reports.utilization(UTIL)
    assert [u["resource"] for u in util] == ["Slice LUTs", "Slice Registers", "Bonded IOB"]
    assert util[0] == {"resource": "Slice LUTs", "used": 1252, "available": "53200",
                       "util_percent": "2.35"}  # fmt: skip
    t = reports.timing(TIMING)
    assert t["wns_ns"] == "0.951" and t["whs_ns"] == "0.034" and t["hold_failing_endpoints"] == "0"
    assert t["verdict"].startswith("All user specified timing constraints are met")
    assert t["clocks"] == [{"clock": "clk_fpga_0", "period_ns": "10.000", "mhz": "100.000"}]
    assert reports.power(POWER)["Total On-Chip Power (W)"] == "1.688"
    d = reports.drc(DRC)
    assert d["checks"][0]["rule"] == "RTSTAT-10" and d["error_rules"] == 0


def test_build_report_finds_files(tmp_path):
    impl = tmp_path / "impl_1"
    impl.mkdir()
    (impl / "top_utilization_placed.rpt").write_text(UTIL)
    (impl / "top_timing_summary_routed.rpt").write_text(TIMING)
    (impl / "top_methodology_drc_routed.rpt").write_text(DRC)  # not the DRC report
    out = reports.build_report([str(impl)], "summary")
    assert out["timing"]["wns_ns"] == "0.951"
    assert set(out["not_available"]) == {"power", "drc"}
    with pytest.raises(reports.ReportError):
        reports.build_report([str(tmp_path / "nothing")], "timing")
    with pytest.raises(reports.ReportError):
        reports.build_report([str(impl)], "bogus")


def test_configure_ps_only_changes_what_is_given():
    s = soc.build_configure_ps(ps_peripherals=["UART1", "TTC0"])
    assert "PCW_${p}_PERIPHERAL_ENABLE" in s and "PCW_FPGA0_PERIPHERAL_FREQMHZ" not in s.split(
        "set props")[1].split("save_bd_design")[0]  # fmt: skip
    assert "PCW_FPGA0_PERIPHERAL_FREQMHZ 50" in soc.build_configure_ps(fclk0_mhz=50)
    with pytest.raises(soc.SocError):
        soc.build_configure_ps()
    with pytest.raises(soc.SocError):
        soc.build_configure_ps(ps_peripherals=["GPIO"])
    # create_zynq_system still sets FCLK0 and the peripherals
    z = soc.build_create_zynq_system(ps_peripherals=["UART1"])
    assert "PCW_FPGA0_PERIPHERAL_FREQMHZ 100" in z and "create_bd_design" in z


def test_modify_design_and_add_sources():
    m = soc.build_modify_design(set_config={"oled_ctrl": {"C_GPIO_WIDTH": 6}}, remove=["leds_0"])
    assert "CONFIG.C_GPIO_WIDTH" in m and "delete_bd_objs" in m and "configure_ps" in m
    with pytest.raises(soc.SocError):
        soc.build_modify_design()
    a = soc.build_add_sources(["C:/w/src/blink.v"], "sim", "tb_blink")
    assert "get_filesets sim_1" in a and "top_lib xil_defaultlib" in a
    with pytest.raises(soc.SocError):
        soc.build_add_sources(["C:/w/x.xdc"], "constraints")
    with pytest.raises(soc.SocError):
        soc.build_add_sources(["relative/blink.v"])


def test_build_hardware_hdl_flow():
    hdl = soc.build_launch_build(top="blink")
    assert "set top {blink}" in hdl and "::vmcp::kv flow hdl" in hdl
    assert hdl.index("flow hdl") < hdl.index("validate_bd_design")  # HDL branch returns first
    assert "flow hdl" not in soc.build_launch_build(design="system")
    status = soc.build_build_status()
    assert "No block design, so no .xsa" in status


def test_tool_list_has_no_redundant_tools():
    from vivado_mcp import server

    names = {t.name for t in asyncio.run(server.mcp.list_tools())}
    assert {"add_sources", "configure_ps", "modify_design", "get_build_report",
            "project_history"} <= names  # fmt: skip
    assert not names & {"close_simulation", "set_active_project", "get_project_command_history",
                        "list_logged_projects", "summarize_simulation_logs"}  # fmt: skip


# ---------------------------------------------------------------- stress-test fixes (group A)


def test_bd_edits_are_transactions():
    for script in (
        soc.build_modify_design(set_config={"sws": {"C_GPIO_WIDTH": 4}}),
        soc.build_add_ip("axi_gpio", config={"C_NOT_A_PARAM": 7}),
        soc.build_connect(external=["sws/GPIO"]),
        soc.build_configure_ps(ps_config={"PCW_USE_M_AXI_GP0": 0}),
    ):
        assert "::vmcp::txn_begin" in script and "::vmcp::txn_revert" in script
        # the revert wraps the edit, the save point comes after the design is opened
        assert script.index("::vmcp::bd") < script.index("set ::vmcp::txn")
    add = soc.build_add_ip("axi_gpio", config={"C_GPIO_WIDTH": 4})
    assert "::vmcp::set_config $c [list" in add and "set_property {CONFIG" not in add
    assert "set_property CONFIG.PCW_USE_M_AXI_GP0 1 $ps" in add  # build_hardware may turn it off
    assert "PCW_USE_M_AXI_GP0 1" not in soc.build_add_ip("axi_gpio", connect_axi=False)
    mod = soc.build_modify_design(set_config={"sws": {"C_GPIO_WIDTH": 4}}, remove=["btns"])
    assert "::vmcp::set_config $c $pairs" in mod and "::vmcp::prune_nets" in mod
    call = "\n::vmcp::shrink_interconnects\n"  # the call, not the prelude proc
    assert call in mod
    assert call not in soc.build_modify_design(set_config={"a": {"B": 1}})


def test_add_sources_quotes_paths_with_spaces():
    s = soc.build_add_sources(["C:/work/with space/c.v"])
    assert "add_files -norecurse -fileset $fs [list $f]" in s
    assert "{C:/work/with space/c.v}" in s


def test_hdl_pin_check_and_unused_gp0():
    hdl = soc.build_launch_build(top="blink")
    assert "::vmcp::pin_check 1" in hdl
    assert "pin_check 1" not in soc.build_launch_build(top="blink", check_pins=False)
    bd = soc.build_launch_build(design="system")
    assert "CONFIG.PCW_USE_$gp" in bd and bd.index("PCW_USE_$gp") < bd.index("validate_bd_design")
    c = soc.build_add_constraints(["C:/w/a.xdc"])
    assert "validate_bd_design -quiet" in c and "::vmcp::pin_check 1" in c


def test_multi_line_errors_keep_their_continuation():
    console = (
        "ERROR: [BD 41-758] The following clock pins are not connected to a valid clock source:\n"
        "/processing_system7_0/M_AXI_GP0_ACLK\n"
        "INFO: [BD 41-1662] next\n"
        "WARNING: [BD 41-721] Attempt to set value '4' on disabled parameter\n"
        "stray line\n"
    )
    out = soc.summarize_console(console)
    assert out["errors"] == [
        "ERROR: [BD 41-758] The following clock pins are not connected to a valid clock source:"
        " /processing_system7_0/M_AXI_GP0_ACLK"
    ]
    assert out["warnings"][0].endswith("disabled parameter")  # warnings are not extended


def test_xparams_lists_fabric_interrupts(tmp_path):
    from vivado_mcp import vitis_runner

    inc = tmp_path / "ps7_cortexa9_0" / "standalone" / "include"
    inc.mkdir(parents=True)
    (inc / "xparameters.h").write_text(
        "#define XPAR_BTNS_BASEADDR 0x41200000\n#define XPAR_FABRIC_BTNS_INTR 29\n"
        "#define XPAR_XGPIOPS_0_BASEADDR 0xe000a000\n"
    )
    _, x = vitis_runner.xparams(tmp_path, "ps7_cortexa9_0")
    assert x["pl_interrupts"] == ["XPAR_FABRIC_BTNS_INTR 29"]
    assert x["pl_peripherals"] == ["XPAR_BTNS_BASEADDR 0x41200000"]


# ---------------------------------------------------------------- group B: symbols, pins, timing


def test_elf_symbols_and_annotation(tmp_path, monkeypatch):
    from vivado_mcp import arm_flow

    elf = tmp_path / "app.elf"
    elf.write_bytes(b"\x7fELF")
    nm = "0010c6b8 00000004 B press_count\n00100610 0000004c T main\n00100000 t _boot\n00000000 a abs\n"
    a2l = "main\nC:/w/src/main.c:39\n??\n??:0\n"
    calls = []

    def fake_gnu(tool, args, vp):
        calls.append(tool)
        if tool == "addr2line" and "0x999999" in args:
            return "??\n??:0\n"  # an address outside this ELF
        return nm if tool == "nm" else a2l

    monkeypatch.setattr(arm_flow, "_gnu", fake_gnu)
    assert arm_flow.symbol_address(elf, "press_count") == (0x10C6B8, 4)
    with pytest.raises(arm_flow.ArmFlowError, match="press_count"):
        arm_flow.symbol_address(elf, "press_cnt")  # close match suggested
    assert "abs" not in arm_flow.elf_symbols(elf)
    assert calls.count("nm") == 1  # cached
    r = arm_flow.annotate_state({"pc": "pc: 00100610", "backtrace": "0  0x100610 | 1 unknown-pc"}, elf)
    assert r["pc_symbol"] == "0x00100610 main (main.c:39)" and "warning" not in r
    other = arm_flow.annotate_state({"pc": "pc: 00999999"}, elf)
    assert other["pc_symbol"].endswith(" ??") and "another program" in other["warning"]


def test_pin_info_from_cache_and_board_file(tmp_path, monkeypatch):
    from vivado_mcp import pins

    monkeypatch.setattr(pins, "CACHE_DIR", tmp_path)
    (tmp_path / "xc7z020clg484-1.tsv").write_text(
        "Y9\t13\tBT_HIGH_RANGE\tIO_L12P_T1_MRCC_13\nF22\t35\tBT_HIGH_RANGE\tIO_L23N_T3_35\n"
        "G22\t35\tBT_HIGH_RANGE\tIO_L24N_T3_35\n"
    )
    xml = tmp_path / "part0_pins.xml"
    xml.write_text(
        '<part_info part_name="xc7z020clg484-1"><pins>'
        '<pin index="0" name="sws_8bits_tri_i_0" iostandard="LVCMOS25" loc="F22"/>'
        '<pin index="1" name="sws_8bits_tri_i_1" iostandard="LVCMOS25" loc="G22"/>'
        '<pin index="2" name="sys_clk" iostandard="LVCMOS33" loc="Y9"/></pins></part_info>'
    )
    monkeypatch.setattr(pins, "board_pins_file", lambda bp: xml)
    r = pins.pin_info(["y9", "sws_8bits", "nope"], "xc7z020clg484-1", "a:zedboard:part0:1.4", None)
    assert [p["pin"] for p in r["pins"]] == ["Y9", "F22", "G22"]
    assert r["banks"]["35"]["voltage_v"] == 2.5 and r["banks"]["13"]["voltage_v"] == 3.3
    assert r["pins"][0]["bank_type"].startswith("HR") and r["unknown"] == ["nope"]
    with pytest.raises(pins.PinError):
        pins.part_pins("bad part!", None)


def test_program_device_warns_on_failed_timing(tmp_path):
    from vivado_mcp import hardware

    (tmp_path / "top_timing_summary_routed.rpt").write_text(TIMING.replace("0.951", "-0.937"))
    bit = tmp_path / "top.bit"
    r = hardware.parse_program_result(f"bitstream={bit.as_posix()}\ndone=1\n")
    assert r["wns"] == -0.937 and "FAILED timing" in r["warning"]
    (tmp_path / "top_timing_summary_routed.rpt").write_text(TIMING)
    assert "warning" not in hardware.parse_program_result(f"bitstream={bit.as_posix()}\n")


def test_group_b_tools_registered():
    from vivado_mcp import server

    tools = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
    assert "pin_info" in tools
    assert "symbol" in tools["arm_memory"].inputSchema["properties"]
    assert "elf" in tools["arm_state"].inputSchema["properties"]
