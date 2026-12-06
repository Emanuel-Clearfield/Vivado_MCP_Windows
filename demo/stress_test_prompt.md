# Stress test: push the vivado MCP tools until something breaks

Give the prompt below to a fresh agent session that has the vivado MCP server connected and
the ZedBoard attached (JTAG + USB-UART, OLED is on the board). The agent gets no hints beyond
the guides the server itself serves (`vivado_guide`, `vivado://guide/*`) and the document
search. Start it in an empty folder (e.g. `C:/work/stress`), not in the MCP repository, so it
cannot read the source code, tests or CLAUDE.md.

Restart the MCP server before the run, so it serves the current code.

## The prompt (paste as-is)

```text
You are testing an MCP server that drives Vivado/Vitis 2025.2 and a ZedBoard (Zynq-7020)
connected to this PC. Your job is to find out how far its tools go: build progressively harder
designs until something fails, and report exactly what broke and why. Failing is a valid,
useful result; hiding a failure is not.

Ground rules
1. Knowledge: start by reading every guide with vivado_guide (overview first). Use only those
   guides, the tool descriptions, and search_docs / read_doc_page (board user guide, Xilinx
   docs). Do NOT open the MCP server's source code, tests or repository files. Do not take pin
   numbers or register addresses from memory: look them up and cite document + page.
2. Tools over Tcl: use the dedicated tools. run_tcl_command is allowed only when no tool can
   do the step. Every time you use it, log: the step, why no tool fit, the exact Tcl. These
   entries are the most important output of this test.
3. Work in C:/work/stress (short paths). One Vivado project per level, named s1, s2, ...
4. Long operations return status "running": keep polling with the matching status tool. If a
   tool hangs, times out, or Vivado stops answering, write down what you called, how long it
   ran and what you saw, then recover with the tools (session_status, stop_session,
   start_session, open_soc_project) and continue. Record how you recovered.
5. Hardware questions you cannot answer from the docs (jumper positions, what is plugged in):
   ask me, do not guess.
6. Verify on the board whenever a level has visible or readable behaviour (LEDs, UART text,
   register reads, the OLED). "It built" is not "it works".
7. Spend at most ~45 minutes on one level. If stuck, mark it FAIL with your best diagnosis
   and move on to the next level.

Levels (do them in order)

L1 Plain HDL, no ARM
  A 4-bit up/down counter on the LEDs, 1 Hz step from the 100 MHz PL clock, direction from a
  slide switch, reset from a push button. Write a self-checking testbench (prints a clear PASS
  or FAIL), simulate it, build, read the build report (utilization, timing, power), program
  the board, confirm on the LEDs.
  Extra: simulate a second testbench that has no $finish and see how the tools cope.

L2 ARM + Xilinx IP
  Zynq PS with UART. AXI GPIO for the 8 LEDs, 8 switches and 5 buttons. A C program on the
  ARM that mirrors the switches onto the LEDs and prints a line on the UART whenever a
  button is pressed. Watch the UART output and confirm with me pressing buttons.

L3 Your own AXI peripheral
  Custom AXI-Lite IP: 8-channel PWM for the LEDs, one 8-bit duty register per channel plus a
  read-only free-running counter register. The ARM program fades the LEDs in and out. Read
  and write the registers directly from the debugger tools (no C) and check the values.

L4 Changing an existing design (on top of L3)
  Without starting over: add a timer peripheral to the PS, change a parameter of an existing
  IP (e.g. GPIO width), remove one IP and its now-unused external ports, rebuild, and compare
  the build report before/after. Rebuild the platform/app as needed and confirm the board
  still works.

L5 Interrupts
  Buttons raise an interrupt into the PS (fabric interrupt). The C program counts presses in
  an interrupt handler and prints the count; the main loop must not poll the buttons.

L6 The OLED
  Show "STRESS TEST OK" and a live counter on the ZedBoard OLED. Find out from the docs how
  the OLED is wired and driven; build whatever hardware and software that needs.

L7 Ethernet (only if L1-L6 are done)
  lwIP echo server on the ARM. Ask me how the board is connected to the network before
  testing; verify with a TCP client from this PC.

L8 Break it on purpose (short, after the levels you finished)
  Try inputs a careless agent would send and check that each fails CLEARLY (useful error
  message, nothing left half-done, the session still usable): a PS peripheral that does not
  exist, an IP parameter that does not exist, a constraint file missing a pin, a build with a
  timing-impossible clock (e.g. 400 MHz), a path with spaces, two tool calls at the same time,
  stopping the session in the middle of a build and continuing afterwards.

Report (write it to C:/work/stress/REPORT.md and paste it at the end)
- Table: level | PASS / PARTIAL / FAIL | wall time | verified on the board how.
- Every run_tcl_command use (step, reason, Tcl).
- Every tool error, hang or wrong result: tool, arguments, what came back (verbatim), what you
  expected, how you got past it.
- Places where a guide or tool description was wrong, missing or misleading (quote it).
- Your ranked list of the 5 most valuable tool improvements, each tied to evidence above.
```

## What to look at in the report (for you, not the agent)
- `run_tcl_command` log: each entry is a tool gap (or a guide gap, if a tool existed).
- L1 extra and L8: whether the tools protect an agent from hangs and give clear errors.
- L4: `configure_ps` / `modify_design` / `get_build_report` on a real design with the ARM side
  rebuilt afterwards; this combination has not been run end to end.
- L5, L7: interrupts and lwIP have not been run on the board through the tools yet.
- L6: whether an agent finds the OLED wiring and protocol from the docs alone.
