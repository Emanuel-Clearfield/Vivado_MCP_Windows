"""Unit tests for the Zynq SoC / ARM tool layer (no Vivado, Vitis or board needed)."""

import os
import threading
import time
from collections import deque
from pathlib import Path

import pytest

from vivado_mcp import arm_flow, axi_ip, soc, soc_tools, vitis_runner

KEYPAD = """
module keypad #(parameter N = 4) (
    input  logic          clk,
    input  logic          rst_n,
    input  logic [N-1:0]  Row,
    output logic [3:0]    Col,
    output logic [3:0]    key,
    output logic          released
);
endmodule
"""


@pytest.fixture()
def keypad(tmp_path):
    f = tmp_path / "keypad.sv"
    f.write_text(KEYPAD)
    return f


# --------------------------------------------------------------------------- axi_ip


def test_parse_ports_and_auto_clock_reset(keypad):
    ports = axi_ip.parse_ports([keypad], "keypad")
    assert [(p.name, p.direction, p.width) for p in ports] == [
        ("clk", "input", 1), ("rst_n", "input", 1), ("Row", "input", 4),
        ("Col", "output", 4), ("key", "output", 4), ("released", "output", 1),
    ]  # fmt: skip
    conn = axi_ip.resolve_connections(
        ports, {"Row": "external", "Col": "external", "key": "reg0", "released": "reg1"}, 4
    )
    assert conn["clk"] == "clk" and conn["rst_n"] == "resetn"


def test_unmapped_port_is_an_error(keypad):
    ports = axi_ip.parse_ports([keypad], "keypad")
    with pytest.raises(axi_ip.AxiIpError):
        axi_ip.resolve_connections(ports, {"Row": "external"}, 4)


def test_prepare_ip_writes_wrapper_and_header(keypad, tmp_path):
    ip = axi_ip.prepare_ip(
        "my_keypad", [str(keypad)], "keypad",
        {"Row": "external", "Col": "external", "key": "reg0", "released": "reg1"},
        str(tmp_path / "repo"),
    )  # fmt: skip
    wrapper = ip.wrapper.read_text()
    assert "module my_keypad_v1_0" in wrapper and "user_logic" in wrapper
    assert "s00_axi_awaddr" in wrapper
    header = ip.header.read_text()
    assert "MY_KEYPAD_KEY_OFFSET" in header and "MY_KEYPAD_RELEASED_OFFSET" in header
    assert (ip.ip_dir / "hdl" / "keypad.sv").is_file()


def test_bad_ip_name():
    with pytest.raises(axi_ip.AxiIpError):
        axi_ip.check_ip_name("My Keypad")


# --------------------------------------------------------------------------- soc builders


def test_tcl_word_quotes_safely():
    assert soc.tcl_word("a b") == "{a b}"
    assert soc.tcl_word("[exec calc] $x") == "{[exec calc] $x}"  # braces: no substitution
    for bad in ("a}b", "a{b", "a\\b", "two\nlines"):
        with pytest.raises(soc.SocError):
            soc.tcl_word(bad)


def test_scripts_carry_the_marker():
    for script in (
        soc.build_design_info(),
        soc.build_create_zynq_system(ps_peripherals=["ENET0", "UART1"]),
        soc.build_launch_build(),
    ):
        assert script.lstrip().startswith(soc.PRELUDE_MARK)


def test_create_project_rejects_long_paths():
    with pytest.raises(soc.SocError):
        soc.build_create_project("C:/" + "x" * 90, "proj")


def test_unknown_ps_peripheral():
    with pytest.raises(soc.SocError):
        soc.build_create_zynq_system(ps_peripherals=["UART9"])


def test_add_ip_uses_gp0_master_and_board_interface():
    s = soc.build_add_ip("axi_gpio", "led_sws", board_interfaces={"GPIO": "leds_8bits"})
    assert "Master $ps/M_AXI_GP0" in s
    assert "xilinx.com:bd_rule:board" in s
    with pytest.raises(soc.SocError):
        soc.build_add_ip("axi_gpio", "bad name")


def test_parse_kv_lists_and_address_map():
    out = soc.parse_kv(
        "design=system\naddress=SEG_a|0x40000000|0x1000|/a/S00_AXI/reg0\n"
        "cell=a|v|p\ncell=b|v|p\nps_peripherals=ENET0 UART1\n"
    )
    assert out["design"] == "system"
    assert out["cells"] == ["a|v|p", "b|v|p"]
    assert out["address_map"][0]["offset"] == "0x40000000"
    assert out["ps_peripherals"] == ["ENET0", "UART1"]


def test_summarize_console_drops_noise():
    out = soc.summarize_console(
        "INFO: x\nWARNING: [Board 49-26] noise\nWARNING: [Synth 8-1] real\n"
        "CRITICAL WARNING: [Vivado 12-1] crit\nERROR: [Common 17-1] bad\n"
    )
    assert out["errors"] == ["ERROR: [Common 17-1] bad"]
    assert out["critical_warnings"] == ["CRITICAL WARNING: [Vivado 12-1] crit"]
    assert out["warnings"] == ["WARNING: [Synth 8-1] real"] and out["warning_count"] == 1
    assert out["ignored_warnings"] == 1  # board-scan noise is counted apart, not in warning_count


def test_logger_project_detection():
    from vivado_mcp.session_logger import SessionLogger

    detect = SessionLogger._detect_project_from_cmd
    assert detect("create_project -force $name $dir -part $p\nputs x") is None  # no line crossing
    assert detect("create_project -force myproj C:/w -part xc7z020clg484-1") == "myproj"
    assert detect("create_project -part xc7z020clg484-1 p2 C:/w") == "p2"
    assert detect("open_project C:/w/zed_soc/zed_soc.xpr") == "zed_soc"
    assert detect('error "VMCP: open it with open_project <path>.xpr"') is None


def test_soc_result_ok_error_running():
    ok = soc_tools.soc_result(
        {"status": "ok", "command": "x", "result": "cell=a|b|c", "console": "WARNING: [X 1-1] w"}
    )
    assert ok["cells"] == ["a|b|c"] and ok["vivado_warnings"] == ["WARNING: [X 1-1] w"]
    assert "command" not in ok and "console" not in ok
    err = soc_tools.soc_result(
        {"status": "error", "error": "while executing\nVMCP: No project", "console": ""}
    )
    assert err["error"] == "No project"
    run = soc_tools.soc_result({"status": "running", "job_id": "j1", "console": "abc"})
    assert run["console_tail"] == "abc" and "j1" in run["next"]


def test_waits_are_capped():
    assert soc_tools.clamp_wait(10_000) == soc_tools.MAX_WAIT
    assert soc_tools.clamp_wait(-5) == 0.0


# --------------------------------------------------------------------------- arm_flow


def test_compile_problems():
    log = (
        "C:/ws/app/src/part1.c:22:39: error: expected ')' before ';' token\n"
        "/x/y/main.c:5: warning: unused variable 'a'\n"
        "main.c:(.text+0x1): undefined reference to `foo'\n"
    )
    got = arm_flow.compile_problems(log)
    assert got[0] == "part1.c:22: error: expected ')' before ';' token"
    assert any("undefined reference" in g for g in got)
    assert got[-1] == "main.c:5: warning: unused variable 'a'"


def test_parse_kv_result():
    out = arm_flow.parse_kv_result("noise\nVMCP status=ok\nVMCP word=0x0:0x1\nVMCP word=0x4:0x2\n")
    assert out == {"status": "ok", "word": ["0x0:0x1", "0x4:0x2"]}


def test_compat_header(tmp_path):
    xp = tmp_path / "xparameters.h"
    xp.write_text(
        "#define XPAR_LED_SWS_BASEADDR 0x41200000\n#define XPAR_XGPIOPS_0_BASEADDR 0xe000a000\n"
        "#define XPAR_XUARTPS_0_BASEADDR 0xe0001000\n#define XPAR_PS7_DDR_0_BASEADDRESS 0x100000\n"
    )
    h = arm_flow.compat_header(xp)
    assert "#define XPAR_LED_SWS_DEVICE_ID XPAR_LED_SWS_BASEADDR" in h
    assert "#define XPAR_LED_SWS_S00_AXI_BASEADDR XPAR_LED_SWS_BASEADDR" in h
    assert "#define XPAR_PS7_GPIO_0_DEVICE_ID XPAR_XGPIOPS_0_BASEADDR" in h
    assert "PS7_UART" not in h  # instance numbering differs: no guessing
    assert "PS7_DDR_0" not in h


def test_platform_args_validation(tmp_path):
    xsa = tmp_path / "d.xsa"
    xsa.write_bytes(b"zip")
    ok = arm_flow.platform_args("C:/w/ws", str(xsa), "zed_platform", "standalone",
                                "ps7_cortexa9_0", ["lwip220"], False)  # fmt: skip
    assert ok["domain"] == "standalone_ps7_cortexa9_0"
    with pytest.raises(arm_flow.ArmFlowError):
        arm_flow.platform_args("C:/w/ws", str(xsa), "p", "linux", "ps7_cortexa9_0", [], False)
    with pytest.raises(arm_flow.ArmFlowError):
        arm_flow.platform_args(
            "C:/w/ws", str(xsa), "p", "standalone", "ps7_cortexa9_0", ["nope"], False
        )
    with pytest.raises(arm_flow.ArmFlowError):  # too long for Windows paths
        arm_flow.platform_args(
            "C:/" + "w" * 90, str(xsa), "p", "standalone", "ps7_cortexa9_0", [], False
        )


def test_xsdb_scripts():
    s = arm_flow.build_mem_script("tcp:127.0.0.1:3121", 0x40000000, 2, [1, 0xFFFFFFFF], 0)
    assert "mwr -force 0x40000000 [list 0x00000001 0xFFFFFFFF]" in s
    assert "mrd -force -value 0x40000000 2" in s
    r = arm_flow.build_run_script(
        Path("C:/w/a.elf"), None, None, "tcp:127.0.0.1:3121", 0, True, True
    )
    assert "dow {C:/w/a.elf}" in r and "rst -system" in r and "fpga -file" not in r
    with pytest.raises(arm_flow.ArmFlowError):
        arm_flow._tcl_path(Path("C:/w/[x].elf"))


def test_xsdb_url_accepts_the_vivado_form():
    assert arm_flow.xsdb_url("localhost:3121") == "tcp:127.0.0.1:3121"
    assert arm_flow.xsdb_url("tcp:10.0.0.5:3121") == "tcp:10.0.0.5:3121"
    s = arm_flow.build_state_script("localhost:3121", 0, "status")
    assert "vmcp_connect {tcp:127.0.0.1:3121}" in s


def _monitor(max_lines=5, live=None):
    """UartMonitor without a serial port: received bytes go through the real ingest()."""
    m = object.__new__(arm_flow.UartMonitor)
    m.port, m.baud = "COM9", 115200
    m._lines = deque(maxlen=max_lines)
    m._seq = m._read_seq = 0
    m.bytes_in = m.dropped = 0
    m._partial = b""
    m._lock = threading.Lock()
    m.started = 0.0
    m.live = live
    m._ser_lock = threading.Lock()
    m._ser = _FakeSerial()
    m.last_rx = time.time()
    m.reopens = 0
    m._last_reopen = 0.0
    m.read_errors = 0
    m.last_error = None
    m._open_port = _FakeSerial
    return m


class _FakeSerial:
    def close(self):
        pass

    def write(self, data):
        return len(data)


def test_uart_stalled_port_is_reopened_on_read():
    m = _monitor(max_lines=50)
    _feed(m, "hello")
    assert m.read(10)["lines"] == ["hello"] and m.reopens == 0  # bytes arrive: no reopen
    m.last_rx -= 60  # a minute without any byte (the stall seen on the ZedBoard USB-UART)
    out = m.read(10)
    assert m.reopens == 1 and "reopened" in out["note"]
    assert "note" not in m.read(10)  # not again right away
    _feed(m, "after reopen")
    assert m.read(10)["lines"] == ["after reopen"]


def _feed(m, *lines):
    m.ingest("".join(f"{t}\r\n" for t in lines).encode())


def test_uart_live_log(tmp_path):
    log = arm_flow.LiveLog(tmp_path / "COM9.log", cap=2000)
    m = _monitor(live=log)
    m.ingest(b"zed_soc ready\r\nBTNU pre")  # a line split across two reads
    m.ingest(b"ssed\r\n" + b"tick\r\n" * 50 + b"done\r\n")
    log._f.flush()
    text = (tmp_path / "COM9.log").read_text()
    assert "zed_soc ready" in text and "BTNU pressed" in text
    assert text.count("tick") == 1 and "[previous line repeated 49 more times]" in text
    assert text.index("repeated 49") < text.index("done")
    m.ingest(b"".join(f"line {i}\r\n".encode() for i in range(200)))  # exceeds the cap
    assert log.paused and "live log paused" in (tmp_path / "COM9.log").read_text()
    assert m.read(5)["lines"][-1] == "line 199"  # the agent's buffer is unaffected
    log.close()
    assert "port closed" in (tmp_path / "COM9.log").read_text()
    cmd = arm_flow.live_view_command(tmp_path / "COM9.log")
    assert ("Get-Content -Wait" if os.name == "nt" else "tail -n 50 -F") in cmd


def test_uart_log_name_is_not_a_device_name():
    # "COM3.log" is the serial device to PowerShell (reserved DOS name); the prefix avoids it.
    assert arm_flow.live_log_path("COM3").name == "uart_COM3.log"
    assert arm_flow.live_log_path("/dev/ttyUSB0").name == "uart_ttyUSB0.log"


def test_viewer_can_be_disabled_and_tell_user_is_set(tmp_path, monkeypatch):
    monkeypatch.setenv(arm_flow.VIEWER_ENV, "0")
    assert arm_flow.open_viewer("COM9", tmp_path / "uart_COM9.log") == "disabled"
    m = _monitor(live=arm_flow.LiveLog(tmp_path / "uart_COM9.log"))
    info = soc_tools.live_info(m, viewer=True)
    assert info["viewer_window"] == "disabled"
    assert "COM9" in info["tell_user"] and info["watch_command"] in info["tell_user"]
    m.live.close()


def test_uart_read_zero_lines_is_not_everything():
    m = _monitor(max_lines=50)
    _feed(m, *[f"l{i}" for i in range(10)])
    assert m.read(0)["lines"] == ["l9"]


def test_uart_monitor_collapses_and_bounds():
    m = _monitor(max_lines=5)
    _feed(m, *(["tick"] * 1000), "key 5")
    out = m.read(10)
    assert out["lines"] == ["tick    [repeated 1000 times]", "key 5"]
    assert m.read(10)["lines"] == []  # only new lines
    _feed(m, *[f"l{i}" for i in range(20)])
    out = m.read(3)
    assert out["lines"] == ["l17", "l18", "l19"]
    assert out["skipped_older_lines"] == 2 and out["buffer_overflow_lines"] == 17


def test_uart_restart_marker_and_repeats_after_read(tmp_path):
    log = arm_flow.LiveLog(tmp_path / "uart_COM9.log")
    m = _monitor(max_lines=50, live=log)
    _feed(m, "oled_hello: HELLO OLED shown")
    assert m.read(10)["lines"] == ["oled_hello: HELLO OLED shown"]
    # Same program again: without the marker its banner vanished into the read line's count.
    m.mark("run_on_arm: starting oled_hello.elf")
    _feed(m, "oled_hello: HELLO OLED shown")
    assert m.read(10)["lines"] == [
        "----- run_on_arm: starting oled_hello.elf -----",
        "oled_hello: HELLO OLED shown",
    ]
    _feed(m, "oled_hello: HELLO OLED shown")  # a repeat of an already read line is new output
    assert m.read(10)["lines"] == ["oled_hello: HELLO OLED shown"]
    log.close()
    text = (tmp_path / "uart_COM9.log").read_text()
    assert text.count("HELLO OLED shown") == 2  # the person's view collapses the 3rd one
    assert "starting oled_hello.elf" in text and "repeated 1 more times" in text


# --------------------------------------------------------------------------- design checks


def test_open_project_sets_board_repo_first():
    s = soc.build_open_project("C:/work/zed_soc/zed_soc.xpr")
    assert s.lstrip().startswith(soc.PRELUDE_MARK)
    assert s.index("::vmcp::board_repo") < s.index("open_project $xpr")
    assert "top_port" in s  # same overview as get_design_info
    with pytest.raises(soc.SocError):
        soc.build_open_project("C:/work/zed_soc/zed_soc.bd")


def test_pin_check_in_constraints_and_build():
    assert "::vmcp::pin_check" in soc.build_add_constraints(["C:/w/a.xdc"])
    assert "(interface: board automation" not in soc.build_add_constraints(["C:/w/a.xdc"])
    on = soc.build_launch_build()
    assert on.index("::vmcp::pin_check]") < on.rindex("launch_runs")  # the block-design launch
    assert "Not started: top-level ports" in on
    assert "Not started" not in soc.build_launch_build(check_pins=False)


def test_design_info_ip_config_and_external_default_name():
    s = soc.build_design_info(cell="oled_ctrl", config_filter="*WIDTH*")
    assert "set cell {oled_ctrl}" in s and "ip_config" in s
    with pytest.raises(soc.SocError):
        soc.build_design_info(cell="bad cell")
    assert "set want [file tail $pn]" in soc.build_add_ip("axi_quad_spi", external=["SPI_0"])
    out = soc.parse_kv(
        "top_port=SPI_0_sck_io: ok\nunconstrained=SPI_0_ss_io\nip_config=C_GPIO_WIDTH=4\n"
        "run_critical=CRITICAL WARNING: x\nrun_warning_count=60\n"
    )
    assert out["top_level_ports"] == ["SPI_0_sck_io: ok"]
    assert out["unconstrained_ports"] == ["SPI_0_ss_io"]
    assert out["ip_config"] == ["C_GPIO_WIDTH=4"]  # value keeps its own "="
    assert out["run_critical_warnings"] == ["CRITICAL WARNING: x"]


# --------------------------------------------------------------------------- vitis_runner


def test_expected_bsp_settings():
    msg = (
        "Invalid Template [ERROR]: For lwip_echo_server the following library config param values "
        "are expected:[ERROR]: - lwip220:[ERROR]:  * lwip220_dhcp: True[ERROR]:  * "
        "lwip220_pbuf_pool_size: 2048[ERROR]: - xiltimer:[ERROR]:  * XILTIMER_en_interval_timer: True"
    )
    assert vitis_runner.expected_bsp_settings(msg) == [
        ("lwip220", "lwip220_dhcp", "true"),
        ("lwip220", "lwip220_pbuf_pool_size", "2048"),
        ("xiltimer", "XILTIMER_en_interval_timer", "true"),
    ]
    assert vitis_runner.expected_bsp_settings("other error") == []


def test_sync_sources_with_template_cmakelists(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    for f in ("main.c", "platform.c", "part2.c"):
        (src / f).write_text("int x;\n")
    (src / "CMakeLists.txt").write_text(
        "collect (PROJECT_LIB_SOURCES echo.c)\ncollect (PROJECT_LIB_SOURCES main.c)\n"
        "collect (PROJECT_LIB_SOURCES platform.c)\n"
    )
    (src / "UserConfig.cmake").write_text(
        'set(USER_COMPILE_SOURCES\n"helloworld.c"\n)\nset(USER_COMPILE_OTHER_FLAGS )\n'
    )
    vitis_runner.sync_sources(src, "vmcp_compat.h")
    cfg = (src / "UserConfig.cmake").read_text()
    assert 'set(USER_COMPILE_SOURCES\n"part2.c"\n)' in cfg  # template files are not listed twice
    assert "-include${CMAKE_SOURCE_DIR}/vmcp_compat.h" in cfg
    lists = (src / "CMakeLists.txt").read_text()
    assert "# removed by vivado-mcp" in lists and "collect (PROJECT_LIB_SOURCES main.c)" in lists


def test_copy_sources_replaces_template_main(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    (src / "helloworld.c").write_text("int main() { return 0; }\n")
    (src / "platform.c").write_text("void init_platform(void) {}\n")
    mine = tmp_path / "part1.c"
    mine.write_text("int main(void) { for (;;); }\n")
    copied, removed = vitis_runner.copy_sources(src, [str(mine)])
    assert copied == ["part1.c"] and removed == ["helloworld.c"]
    assert (src / "platform.c").is_file()
