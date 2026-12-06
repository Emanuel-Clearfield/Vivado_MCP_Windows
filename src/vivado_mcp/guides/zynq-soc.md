# Zynq SoC flow: ARM + FPGA on the ZedBoard (no Tcl needed)

Build a system where the ARM (Zynq processing system, PS) talks to your logic in the FPGA
(programmable logic, PL) over AXI, then write and run C on the ARM. Every step is one tool;
you never have to write Vivado Tcl. Tested with Vivado/Vitis 2025.2 and an Avnet ZedBoard.

## The flow

| # | Step | Tool | Typical time |
|---|------|------|--------------|
| 1 | Project for the board | `create_soc_project(project_dir="C:/work", name="lab1")` | 20 s |
| 1b | ...or continue an existing one | `open_soc_project(project="C:/work/lab1/lab1.xpr")` | 10-20 s |
| 2 | ARM (PS7) in a block design | `create_zynq_system(ps_peripherals=["ENET0","UART1","TTC0"])` | 20 s |
| 3 | Xilinx / third-party IP | `add_ip_to_design(...)` | 20-60 s |
| 4 | Your own HDL as an AXI IP | `create_axi_ip(...)` | 30-60 s |
| 5 | Extra wiring / external pins | `connect_design(...)` | 10 s |
| 6 | Pin constraints | `add_constraints(files=[...xdc])` | 5 s |
| 7 | Bitstream (background) | `build_hardware()` then `hardware_build_status(wait=240)` until `state` is `done` | 5-15 min |
| 8 | ARM platform (BSP) | `create_arm_platform(workspace="C:/work/ws", xsa=<exported_xsa>)` | 70 s |
| 9 | ARM application | `create_arm_app(workspace, name, template, sources=[...])` | 30 s |
| 10 | Compile | `build_arm_app(workspace, name)` | 10-25 s |
| 11 | Serial console | `uart_monitor(action="list")`, then pass `uart_port` to run_on_arm | - |
| 12 | Run on the board | `run_on_arm(elf, xsa, uart_port="COM5")` | 10-20 s |
| 13 | Watch output | `uart_monitor(action="read")` | - |

Changing your mind later: `configure_ps(...)` changes the PS (e.g. add TTC0),
`modify_design(set_config={cell: {...}}, remove=[...])` changes IP parameters or deletes
cells/ports. After `hardware_build_status` says done, `get_build_report()` gives utilization,
timing and power.

`get_design_info()` shows the current state at any time (cells, ports, address map, runs, XSAs,
`top_level_ports` with their pin status). `get_design_info(cell="oled_ctrl")` adds that IP's
parameters (`ip_config`), e.g. to check a `config` you passed. Never use raw `open_project`:
`open_soc_project` also sets up the board files, which a new session needs.

## Without the ARM: plain HDL

```
create_soc_project(project_dir="C:/work", name="blink")      # board files, or board="", part=...
add_sources(files=["C:/work/src/blink.v"], top="blink")
add_sources(files=["C:/work/src/tb_blink.v"], kind="sim", top="tb_blink")   # optional
add_constraints(files=["C:/work/src/blink.xdc"])               # pins + create_clock
build_hardware()  ->  hardware_build_status(wait=240)  ->  get_build_report()
program_device(bitstream=<bitstream>)
```
No block design means no `.xsa`; `run_simulation()` runs the testbench (1 ms by default, or
`run_time="5 ms"`; end it with `$finish` and print `TEST PASS` / `TEST FAIL`).

## Long operations: status "running"

Every tool waits at most `wait` seconds (max 240). If the work is not finished it returns
`status: "running"` and a `job_id`. Nothing is lost: call `job_status(job_id, wait=120)` until
it finishes. The bitstream build is different: `build_hardware` only starts it, and you poll it
with `hardware_build_status(wait=240)`.

## Step details

### 1-2. Project and PS
- Use a short folder (`C:/work`). Deep paths break IP generation on Windows (260-char limit);
  `create_soc_project` refuses paths that are too long.
- `ps_peripherals` lists what stays enabled in the PS; everything else is turned off.
  On the ZedBoard keep **UART1** (USB-UART, your printf) and **ENET0** for Ethernet.
- **Keep TTC0 enabled if you will use lwIP** (Ethernet/TCP). Older (SDK) labs say "turn Timer0
  off" because the old echo server used the SCU timer; the Vitis 2025.2 lwIP templates refuse a
  design without a TTC.
- A PS-only design (e.g. just Ethernet, no IP in the PL) is fine: `build_hardware` turns off
  the PS's unused AXI master port (`M_AXI_GP0`), which would otherwise fail validation.

### 3. Adding IP (example: LEDs and switches on one AXI GPIO)
```
add_ip_to_design(ip="axi_gpio", instance="led_sws",
                 board_interfaces={"GPIO": "leds_8bits", "GPIO2": "sws_8bits"})
```
Board interfaces wire the pins AND their constraints, so no XDC lines are needed for them.
`create_soc_project` returns the board's interface names (`btns_5bits`, `leds_8bits`, `sws_8bits`).
Third-party IP in a folder (e.g. a ZedboardOLED repo): pass `ip_repo="C:/.../ip_repo"` and
`external=[...]` for the pins that leave the chip.

### 4. Your own module as an AXI IP
```
create_axi_ip(name="keypad", hdl_files=["C:/work/hdl/keypad.sv"], top_module="keypad",
              connections={"Row": "external", "Col": "external",
                           "key": "reg0", "released": "reg1"})
```
- A port mapped to `regN` is one 32-bit register at byte offset `4*N`. Module outputs are read
  by the ARM, module inputs are written by the ARM. `reg2[7:0]` uses part of a register.
- Clock and reset ports named `clk`, `rst_n`, `reset`, ... are connected automatically.
- `regN_wr` / `regN_rd` give a 1-clock pulse when the ARM writes/reads register N (for FIFOs,
  "clear on read" flags).
- The result gives `header`: a C header with `<NAME>_<PORT>_OFFSET` macros. Pass it to
  `create_arm_app(sources=[...])`.
- Changed the HDL? Run the same call again: the IP is repackaged and the cell upgraded.
- Ports mapped to `external` become top-level pins named like the HDL port (`leds`, not
  Vivado's `leds_0`; rename with `external_names`). They need lines in your `.xdc`.
- Same in `add_ip_to_design` / `connect_design`: `external=["SPI_0"]` gives port `SPI_0`
  (Vivado alone would say `SPI_0_0`); a name already taken keeps Vivado's `_0` name.

### 6. Constraints
Every external port that is not a board interface needs, in an `.xdc`:
```
set_property PACKAGE_PIN Y11 [get_ports {Col[0]}]
set_property IOSTANDARD LVCMOS33 [get_ports {Col[*]}]
```
Which IOSTANDARD? `pin_info(pins=["F22", "T22"])` (or a board interface: `pins=["sws_8bits"]`)
gives each pin's bank and the I/O standard / bank voltage the board files use; all pins of one
bank need IOSTANDARDs of that bank's voltage.
`add_constraints` returns `top_level_ports`: the names the `.xdc` must use (exactly, they are
the HDL wrapper's ports, not the block design's) and their state (`ok`, `no PACKAGE_PIN`,
`board interface`). `unconstrained_ports` lists what is still missing.
- An interface with tri-state pins (SPI, IIC, a GPIO with inputs and outputs) becomes `<port>_io`
  ports in the wrapper: AXI Quad SPI `SPI_0` -> `SPI_0_sck_io`, `SPI_0_io0_io` (MOSI),
  `SPI_0_io1_io` (MISO), `SPI_0_ss_io[0]`. An all-output GPIO stays `<port>_tri_o[n]`.
- EVERY one of them needs PACKAGE_PIN and IOSTANDARD, also the ones you do not use (SPI MISO/SS
  for a write-only display): put them on a free pin of a 3.3 V bank, e.g. a Pmod pin you leave
  empty, with LVCMOS33. Without a pin they default to 1.8 V and placement fails
  (`[Place 30-58] IO placement is infeasible`).
Use `search_docs` for board pin locations (e.g. "ZedBoard Pmod JA pins"). Part B style "replace
the XDC": `add_constraints(files=[part2.xdc], replace_existing=true)`.

### 7. Build
`build_hardware()` validates the design (errors such as unconnected pins come back at once),
refuses to start while a top-level port has no pin in the `.xdc` files (instead of failing in
placement minutes later), creates the HDL wrapper and starts the runs. Then `hardware_build_status(wait=240)` (it polls
every 20 s; `waited_s` / `polls` show how long it waited), repeated
until `state` is `done` (it exports the `.xsa`, field `exported_xsa`) or `failed` (`log_errors`
names the problem; most common: a port without PACKAGE_PIN). `wns < 0` = timing failed.
`run_warning_count`, `run_critical_count` and `run_critical_warnings` summarise the run logs.

### 8-10. ARM software
- `create_arm_platform(workspace, xsa, libs=["lwip220"])` for TCP/IP (lab Part B); no libs for
  plain programs. The result lists `xparameters.pl_peripherals`: the base-address macros, e.g.
  `XPAR_LED_SWS_BASEADDR`, `XPAR_KEYPAD_0_BASEADDR`, and with fabric interrupts
  (`create_zynq_system(fabric_interrupts=true)`) `xparameters.pl_interrupts`: the interrupt IDs
  for `XScuGic_Connect`, e.g. `XPAR_FABRIC_BTNS_INTR 29`.
- After a hardware change: `create_arm_platform(..., overwrite=true)`, then `build_arm_app`.
- Templates: `hello_world`, `empty_application`, `lwip_echo_server`, `peripheral_tests`,
  `freertos_hello_world`, ... A source file with `main()` replaces the template's main file.
  Part B: `template="lwip_echo_server", sources=[main.c], remove_files=["echo.c"]`. BSP settings
  the template needs (lwIP DHCP, pbuf pool, xiltimer) are applied automatically
  (`bsp_settings_applied`).
- Compile errors come back as `compile_errors` ("file:line: error: ..."). Fix the file and call
  `build_arm_app(workspace, name, sources=[that file])`.

### Old lab code (SDK era)
Vitis 2025.2 BSPs only define `XPAR_<INSTANCE>_BASEADDR`; drivers take base addresses
(`XGpio_Initialize(&g, XPAR_LED_SWS_BASEADDR)`). The tools generate `vmcp_compat.h` (included
before every file) so these old names still work:
`XPAR_<X>_DEVICE_ID`, `XPAR_<IP>_S00_AXI_BASEADDR`, `XPAR_PS7_GPIO_0_DEVICE_ID`. And
`vmcp_compat.c` supplies `platform_enable_interrupts()`, which the old lwIP main.c calls (the
2025.2 `init_platform()` already starts the timer interrupt). Old lwIP code must still define
`struct netif *echo_netif;` and set it, as the old template did.
Not covered: `xtime_l.h` no longer exists (2025.2 uses `xiltimer.h`; `XTime_GetTime` and
`usleep` are there). A stress test saw `XTime_GetTime()` return 0 until the timer was set up
by a first `usleep`: call `usleep(1)` once before measuring time.

### 11-13. Running and the UART
1. Board: PROG USB (JTAG) and UART USB connected, power on, boot-mode jumpers on **JTAG**
   (positions: `search_docs("ZedBoard boot mode jumpers JTAG")`).
2. `uart_monitor(action="list")`: the ZedBoard UART is the Cypress port (`likely_zedboard_uart`).
3. `run_on_arm(elf=<elf>, xsa=<xsa>, uart_port="COM5")`: resets the board, loads the bitstream,
   initialises the PS (ps7_init), downloads and starts the program. The UART is opened first,
   so the first prints are captured.
4. `uart_monitor(action="read")` for new output; `action="write", text="..."` to send input.
   **Live view for the user:** `open` (and `run_on_arm` with `uart_port`) opens a terminal
   window on the user's screen, titled "UART COM3 (live)", that shows the board's output live
   (once per port; reopened by the next open if the user closed it). ALWAYS pass the result's
   `tell_user` sentence on to the user. The result also has `live_log` and `watch_command` (e.g.
   `Get-Content -Wait -Tail 50 -Encoding UTF8 '...\uart\uart_COM3.log'`) so they can watch the
   board's output live in a terminal. They must NOT open the COM port in PuTTY / Tera Term /
   Vitis: Windows lets only one program open it, and this server holds it. `run_on_arm` writes a
   `----- run_on_arm: starting <elf> -----` line first, so each run's output is separate. Repeated identical
   lines appear once plus "[previous line repeated N more times]"; after 10 MB the live log
   pauses (re-open the port to resume).
5. Without writing C: `arm_memory(address=<base>, count=4)` reads your IP's registers (base =
   the IP's `offset` in `get_design_info()`'s `address_map`, e.g. "0x40000000"),
   `write=["0x1"]` writes them. `arm_memory(symbol="press_count")` reads a global/static C
   variable of the running program by name (address and size from the ELF run_on_arm loaded).
   `arm_state()` shows whether the program runs or where it is stuck, with function names and
   file:line (`pc_symbol`, `backtrace_symbols`); `arm_state(action="stop")` for a stable
   backtrace, then `action="continue"`.

**Do not print on every loop iteration.** A `while(1)` that prints each pass floods the UART
(115200 baud is ~11 KB/s). The monitor survives it (bounded buffer, repeated lines collapsed,
`warning` when the rate is high) but the output is useless and the program slows down.
Print when something changes:
```c
if (sw != last_sw) { xil_printf("switches=%02x\r\n", sw); last_sw = sw; }
```

## When something fails

| Symptom | Cause / fix |
|---------|-------------|
| `Board interface ... does not exist` | Use a name from `create_soc_project`'s `board_interfaces`. |
| build `failed`, `[DRC NSTD-1]` / `UCIO-1` | An external port has no PACKAGE_PIN/IOSTANDARD in an .xdc. |
| `[Place 30-58] IO placement is infeasible` | Unconstrained ports (often unused SPI/IIC `_io` pins) default to 1.8 V; give them a 3.3 V pin. |
| `build_hardware`: "Not started: top-level ports without PACKAGE_PIN" | Add the listed ports to an .xdc (names from `top_level_ports`). |
| `lwip_echo_server requires at least one timer` | Enable TTC0 in the PS, rebuild, `create_arm_platform(overwrite=true)`. |
| `undefined reference to 'echo_netif'` | Old lwIP main.c must define `struct netif *echo_netif;`. |
| `workspace ... already in use` | The Vitis IDE has this workspace open: close it or use another folder. |
| `No Zynq APU target on the JTAG chain` | Board off, JTAG cable not connected, or boot jumpers not on JTAG. |
| No UART output | Wrong COM port, UART1 disabled in the PS, or the program prints before `run_on_arm(uart_port=...)` opened it. |
