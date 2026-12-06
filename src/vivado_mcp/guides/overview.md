# Vivado MCP: overview

You drive ONE persistent Vivado session through Tcl. State (open project, variables,
loaded designs) survives between calls until `stop_session`.

## Tools
| tool | use |
|---|---|
| `start_session(show_window?, gui?)` | Attach to a running Vivado or launch one. `run_tcl_command` also does this on demand. If the user opened their own Vivado GUI to the agent, it attaches to that (`gui: true`, status `attached_gui`); see "The user's Vivado GUI" below. |
| `run_tcl_command(command, wait=60)` | Run Tcl as a background job; waits up to `wait` s. |
| `job_status(job_id?, wait=0)` | Collect a job that was still `running`. |
| `console_tail(lines=100)` | Last lines of Vivado's transcript. Safe while a job runs. |
| `session_status()` | alive / busy / running_job / paths. |
| `stop_session()` | Stop Vivado, also one an earlier MCP process left running. Kills it (with child processes such as the simulator) if a command is running or hung: the only way to cancel. In the user's GUI it only disconnects (`detached`) and never kills. |
| `run_simulation(top?, run_time?, rerun?)` | Behavioral / post-synthesis simulation with PASS/FAIL parsing (closes an open simulation first; runs `run_time`, default 1 ms, or until `$finish`; `rerun=false` only re-reads the logs). Print `TEST PASS` / `TEST FAIL` from the testbench. |
| `list_project_artifacts`, `read_project_artifact` | Read files under a project's `.runs` / `.sim`. |
| `project_history(project?)` | Commands logged per project; no project = list of projects. |
| `list_hw_devices()`, `program_device(bitstream?, device?, probes?)` | JTAG chain of the connected board; program the FPGA (default: newest `.bit` of `impl_1`). |
| Design tools (no Tcl needed) | Projects: `create_soc_project`, `open_soc_project`. HDL: `add_sources`, `add_constraints`, `pin_info` (pin -> bank, voltage, board IOSTANDARD). Zynq/IP: `create_zynq_system`, `configure_ps`, `add_ip_to_design`, `create_axi_ip`, `connect_design`, `modify_design`. Build: `build_hardware`, `hardware_build_status`, `get_build_report`, `get_design_info`. ARM: see `vivado_guide('zynq-soc')`. Prefer them over raw Tcl. |
| `search_docs(query, top_k?, source_file?)` | Search reference PDFs (board user guides, datasheets) for pins, clocks, banks, jumpers. Returns chunks with file + page; cite them. |
| `list_docs()`, `read_doc_page(source_file, page)` | What documents exist; full text of one page around a hit. |

## Result fields (`run_tcl_command`, `job_status`)
- `status`: `ok`, `error`, `running` (still going), `busy` (another job holds Vivado).
- `result`: the Tcl return value.
- `console`: everything Vivado PRINTED during the command: `INFO:`, `WARNING:`,
  `CRITICAL WARNING:`, `ERROR:` and `puts` text. **Read this first when something fails.**
  Vivado's Tcl error is often only "'X' failed due to earlier errors".
- `error`: Tcl error text, null when ok.
- `job_id`: pass to `job_status`.
- `console_complete` / `console_truncated`: whether the whole slice arrived / was capped.
  The full transcript is always available with `console_tail`.

## Rules
1. Vivado runs one command at a time. During a job, new commands return `busy` at once.
2. A `running` result is NOT a failure. Vivado keeps working. Call `job_status(wait=60)`
   repeatedly, and glance at `console_tail` for progress.
3. A Vivado `ERROR` aborts the rest of that command (later lines do not run).
4. Return code 2 (`return`) counts as ok.
5. `stop_session` while a job runs kills Vivado and loses unsaved in-memory state.
   Save/close projects first when you can.
6. Console text contains only what Vivado printed. A command that prints nothing has an
   empty `console`; look at `result`.

## The user's Vivado GUI
The user can open their running Vivado GUI to you: they run the line from
`start_session(gui=true)`'s error in the GUI's Tcl Console
(`source -notrace {.../vivado_socket_server.tcl}`). Then:
- `start_session()` attaches to it automatically (`gui: true`). You work on the project,
  block design and runs the user has open: check with `get_design_info` / `session_status`
  before changing anything, and do not open or close projects unless asked.
- Every command FREEZES the user's window while it runs (one Tcl thread); clicks made
  meanwhile are replayed afterwards and can fail. Keep commands short: use the design tools
  (`build_hardware` starts the runs in the background), never `launch_runs -wait` or
  `wait_on_run`. Commands of 2 s or more print `[agent] command took N s` in the GUI.
- Nothing can cancel a running command in the GUI: `stop_session` only disconnects
  (and refuses while a command runs). The user's Vivado is never killed.
- If the user closes the GUI (or runs `vss_shutdown`), tools return an error saying the GUI
  is gone and `session_status` shows `gui_closed: true`. Nothing switches to another Vivado
  by itself: ask the user, then either they reopen the GUI and run the `source` line again,
  or you call `start_session()` to continue in the MCP's own Vivado (without their project).
- `start_session(gui=false)` switches to the MCP's own background Vivado; `gui=true`
  switches back (neither one is stopped). `show_window` does nothing in the GUI.

## Board and part facts: search the documents, do not guess
Pin locations, I/O standards, clock frequencies and part numbers come from the board's
documentation. Before writing constraints (`set_property PACKAGE_PIN ...`, `IOSTANDARD`,
`create_clock -period ...`), call `search_docs` with a specific query (e.g.
"ZedBoard GCLK pin and frequency"), then `read_doc_page` on the hit to confirm, and cite
source and page. If `search_docs` returns an error (not configured, empty database,
embedding server down) say so instead of inventing values.
