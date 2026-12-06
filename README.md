# Vivado MCP Server (Windows-Native)

Vivado MCP Server is a Model Context Protocol (MCP) server that lets LLM clients
control a persistent AMD/Xilinx Vivado Tcl session on Windows and get back
**what actually happened**: the Tcl result, whether it failed, and everything
Vivado printed (INFO / WARNING / ERROR messages included).

## How it works

Vivado itself hosts a small Tcl socket server (`vivado_socket_server.tcl`). The MCP
server sends one JSON request per command over loopback and Vivado answers directly
from its own Tcl interpreter, so there is no prompt scraping.

- **Reliable success/failure**: Tcl return codes become `status: ok | error`.
- **Console capture**: Vivado is launched with `-log`; each command's slice of that
  transcript is returned as `console` (Vivado 2025.2 has no `redirect`, and its
  messages bypass Tcl's channels, so the log is the only place they can be read).
- **Survives MCP restarts**: Vivado keeps running; `start_session` re-attaches to it
  instead of launching a second one (cold start is ~30 s).
- **Secured**: loopback only, per-session random token required on every request;
  anything that is not a JSON object (e.g. an HTTP request from a web page) is dropped.
- **Audit trail**: per-project command history and a replayable `.tcl` journal.

Why this design beat a stdin/stdout pipe wrapper (and a TCP layer on top of it):
see [docs/BACKEND_DECISION.md](docs/BACKEND_DECISION.md). The old modules live in `legacy/`.

## Requirements

- Windows 10/11
- Python 3.10+
- Vivado installed locally (developed against 2025.2)
- `uv` (recommended) or `pip`

## Quick install

```bash
git clone <your-repo-url>
cd Vivado_MCP_Windows
uv sync
```

## Vivado path configuration

The server resolves `vivado.bat` in this order:

1. `start_session` tool argument `vivado_path`
2. Environment variable `VIVADO_BAT_PATH`
3. PATH lookup (`vivado.bat` or `vivado`)
4. Common install locations (`C:\AMDDesignTools\2025.2\...`, `C:\VIVADO\2025.2\...`, `C:\Xilinx\Vivado\2025.2\...`)

Recommended: set `VIVADO_BAT_PATH` explicitly.

```powershell
$env:VIVADO_BAT_PATH = "C:\AMDDesignTools\2025.2\Vivado\bin\vivado.bat"
```

## Run the MCP server

```bash
uv run vivado-mcp
```

This is a stdio MCP server: it waits for MCP messages from a client and looks idle
when run directly in a terminal. **Restart it after updating the code** so the
client loads the new tools.

## MCP client configuration

* You must insert the directory of where you installd the vivado-mcp server
```json
{
	"mcpServers": {
		"vivado": {
			"command": "uv",
			"args": ["run",
			"--directory",
            "DIRECTORY TO THE VIVADO MCP FOLDER",
			 "vivado-mcp"],
			"env": {
				"VIVADO_BAT_PATH": "C:/AMDDesignTools/2025.2/Vivado/bin/vivado.bat"
			}
		}
	}
}
```

### Optional: document search (RAG)

The agent can search reference PDFs (board user guides, datasheets) through `search_docs`.
Everything lives in this project's `rag/` folder: `config.yaml` (tracked), `sources/` for the
PDFs and `db/` for the LanceDB database (both git-ignored).

1. Install the extra once: `uv sync --extra rag`.
2. Start the embedding model named in `rag/config.yaml` (default: `bge-base-en-v1.5-fp16-ov`
   on OVMS at `http://localhost:8000`, OpenAI-compatible `/v1/embeddings`).
3. Put PDFs in `rag/sources/` and build the database:

```bash
uv run --extra rag vivado-docs ingest rag/sources
```

4. Add `"--extra", "rag"` before `"vivado-mcp"` in the MCP client `args` and restart it.

The same embedding model must be used for ingesting and searching; after changing it, delete
`rag/db` and ingest again. `vivado-docs list`, `remove <file>`, `reindex` and `config` manage
the database. To query it from a terminal (same search as the agent's `search_docs`):

```bash
uv run --extra rag vivado-docs search "ZedBoard 100 MHz clock pin" -k 5
```

`-s <file>` limits it to one document, `--json` prints the raw result, and
`vivado-docs page <file> <page>` prints a whole page. `VIVADO_MCP_RAG_CONFIG` points at a different config file if needed.
Embeddings come only from a local server (OVMS; LM Studio and Ollama also work); no cloud
service or API key is used.

## Tools

### Session
- `start_session(vivado_path?, show_window?, project?, host?, port?, gui?)`: attach to a running Vivado or launch one (or the user's own Vivado GUI, see "Use your open Vivado GUI" below). `show_window=true` opens a window that shows Vivado's console output live (a read-only view of the console log; closing it does not stop Vivado, calling `start_session` again reopens it).
- `run_tcl_command(command, wait=60)`: run Tcl as a **background job** and wait up to `wait` seconds. If it finishes, you get the full result; if not, you get `status: running` and a `job_id` while Vivado keeps going (starts/attaches a session if needed).
- `job_status(job_id?, wait=0)`: collect a job's outcome (default: the most recent job). `wait=N` blocks up to N seconds. While running it returns `elapsed_s` and the console so far.
- `console_tail(lines=100)`: last N lines of Vivado's transcript. Only reads the log file, so it works **while a long command is still running**.
- `session_status()`: alive / attached / busy / running_job / pid / port / console log path.
- `stop_session()`: stop Vivado, also one an earlier MCP process left running (in your GUI it only disconnects). If a command is still running or timed out (hung), the Vivado process tree is killed by pid (the only way to cancel); `session_status` shows such a command as `hung`.

### Use your open Vivado GUI
You can hand your running Vivado GUI (with your project open) to the agent instead of the
hidden background Vivado. In the GUI's **Tcl Console** run (path of your checkout):

```tcl
source -notrace {C:/path/to/Vivado_MCP_Windows/src/vivado_mcp/vivado_socket_server.tcl}
```

It prints `this Vivado GUI is open to the agent (port N)` and writes
`~/.vivado_mcp/logs/gui_session.json` (a free port, a random token, the GUI's `vivado.log`).
The agent's `start_session` attaches to it automatically (`start_session(gui=true)` only
accepts the GUI and its error shows the exact `source` line). Then:

- Everything the agent does happens in your GUI, and Vivado's messages are captured from
  the GUI's log as usual.
- The GUI is frozen while an agent command runs (Vivado has one Tcl thread). Clicks made
  meanwhile are replayed afterwards and may fail (seen: an IP customization dialog); just
  retry them. Commands of 2 s or more print `[agent] command took N s`.
- If you close the GUI, the agent's next command fails with "the Vivado GUI is gone" instead of
  silently continuing in the background Vivado; only an explicit `start_session()` moves it there.
- `stop_session` only disconnects; your Vivado is never killed by the agent. To stop
  serving the agent yourself, run `vss_shutdown` in the Tcl Console. Sourcing the file
  again restarts the server (new port and token).

### Guides for the agent
Four markdown guides ship in `src/vivado_mcp/guides/` and are exposed as MCP resources: `vivado://guide/overview`, `vivado://guide/workflow`, `vivado://guide/tcl-cheatsheet`, `vivado://guide/troubleshooting`. The `vivado_guide(topic?)` tool returns the same text for clients that do not surface resources. Edit the `.md` files to change what the agent is told.

### `run_tcl_command` result

| field | meaning |
|---|---|
| `status` | `ok`, `error` (Tcl error), `running` (still going: poll `job_status`) or `busy` (another job holds Vivado; returned immediately, with its `job_id`) |
| `job_id` | id for `job_status` |
| `result` | the Tcl return value |
| `console` | everything Vivado printed during the command, including `INFO:`/`WARNING:`/`ERROR:` messages. **The reason for a failure is usually here**: Vivado's Tcl error is often just "failed due to earlier errors". |
| `error` | Tcl error text, `null` when ok |
| `console_complete` / `console_truncated` | whether the full slice arrived / was capped (the log keeps everything; use `console_tail`) |
| `duration_ms`, `code` | timing and Tcl return code |

Operating rules (Vivado's Tcl loop is single-threaded):
- While a command runs, Vivado answers nothing else, so a new `run_tcl_command` returns `status: busy` at once instead of queueing. Poll with `job_status` / `console_tail` (both are safe while a job runs).
- Long steps (`launch_runs ... -wait_on_run`, `run all`, bitstream) can be sent as-is: the connection stays open for the whole job (ceiling 4 h) and the agent collects the result with `job_status(wait=...)`.
- There is no way to cancel a running Vivado command except `stop_session`, which kills the process (a new session is then needed).
- A Vivado `ERROR` aborts the rest of that command.

### Board programming (Hardware Manager)
- `list_hw_devices(hw_server_url?)`: connect to `hw_server` (launched by Vivado on first use, ~30 s) and list JTAG targets and devices: name, part, `is_fpga` (false for the Zynq `arm_dap_*` debug port) and `done` (DONE pin). Read-only.
- `program_device(bitstream?, device?, probes?, run="impl_1", target?, hw_server_url?)`: program the FPGA over JTAG. Without `bitstream` it uses the newest `.bit` of the open project's `impl_1` run and reports `run_status` / `run_needs_refresh`. The ARM debug port is skipped automatically; `device` / `target` are only needed for multi-FPGA chains or several cables. Returns `done: true` when the design is running. Programming is volatile; flash and SD card are not touched.

Both run as background jobs like `run_tcl_command` (`status: running` + `job_id` if the connect takes longer than `wait`).

### Zynq SoC: ARM + FPGA without Tcl (ZedBoard)
Tools for the full "ARM talks to my logic over AXI" flow (e.g. a university SoPC lab). The agent
passes plain arguments; the tools generate the Vivado Tcl, Vitis Python and XSDB scripts.
Full walkthrough for the agent: `vivado_guide('zynq-soc')`.

| Tool | What it does |
|------|--------------|
| `create_soc_project` | Project for a board (zedboard, zc702, zc706; installs board files if missing) or a bare part (any FPGA) |
| `open_soc_project` | Open an existing `.xpr` (board files set up first); returns the design overview |
| `add_sources` | HDL design or testbench files (used in place) and the top module; HDL-only designs need no block design |
| `create_zynq_system` | Block design + PS7 with board preset; choose PS peripherals (ENET0, UART1, TTC0 ...) and FCLK0 |
| `configure_ps` | Change the PS7 later (peripherals, FCLK0, interrupts, raw PCW parameters) |
| `add_ip_to_design` | Add an IP, wire it to the ARM (AXI automation), board interfaces (`leds_8bits` ...), external pins, extra IP repos |
| `create_axi_ip` | Wrap your Verilog/SV/VHDL module as an AXI4-Lite IP: ports -> registers / external pins; packages, adds, returns a C header |
| `connect_design` | Manual connections and external ports |
| `modify_design` | Change parameters of existing cells (an ignored value is an error); delete cells (with their orphaned ports and dangling nets) or ports; all or nothing |
| `pin_info` | Bank, bank type and the board files' IOSTANDARD / bank voltage of package pins, board pin names or a whole board interface (first call per part ~15 s, then cached) |
| `add_constraints` | Add / replace `.xdc` files; lists the wrapper's top-level ports (exact names, `*_io` for tri-state) and which still lack a pin |
| `get_design_info` | Cells, ports, pin-constraint status, address map, runs, XSAs; `cell=` lists an IP's parameters |
| `build_hardware` / `hardware_build_status` | Block design or HDL top: validate, check every port has a pin, wrapper, start synth+impl+bitstream; poll (timing, run warnings); export the `.xsa` |
| `get_build_report` | Utilization / timing / power / DRC summary from the run report files (instant, no `open_run`) |
| `create_arm_platform` | Vitis platform/BSP from the `.xsa` (standalone or FreeRTOS, libs such as `lwip220`) |
| `create_arm_app` / `build_arm_app` | App from a template (hello_world, lwip_echo_server ...) with your C files; compile errors as `file:line` |
| `run_on_arm` | JTAG: reset, bitstream, ps7_init, download and run the ELF (XSDB) |
| `arm_memory` / `arm_state` | Read/write registers or C variables by name (`symbol`) over JTAG; run state, PC and backtrace with function names and file:line |
| `uart_monitor` | Serial console: list / open / read / write / close |

- Vivado tools are jobs of the session; Vitis and XSDB run as separate processes (their whole
  process tree is removed afterwards, so no Vitis server keeps the workspace locked). Every wait
  is capped at 240 s; longer work returns `status: running` + `job_id` for `job_status`.
- Lab code written for the old SDK compiles unchanged: a generated, force-included
  `vmcp_compat.h` maps `XPAR_<X>_DEVICE_ID` / `XPAR_<IP>_S00_AXI_BASEADDR` /
  `XPAR_PS7_GPIO_0_DEVICE_ID` to the 2025.2 `XPAR_<X>_BASEADDR` names.
- The UART is drained continuously into a bounded buffer with repeated lines collapsed, so a
  program that prints in a loop cannot stall the board or flood the agent.
- **Watch the UART live yourself:** when a port is opened (`uart_monitor(action="open")` or
  `run_on_arm(uart_port=...)`), a terminal window titled "UART COM3 (live)" opens on your screen
  and shows the board's output as it arrives: one window per port, kept across MCP server
  restarts, reopened by the next open if you closed it. Turn it off with
  `VIVADO_MCP_UART_VIEWER=0` (or `viewer=false`). Every received line is also appended,
  timestamped, to `~/.vivado_mcp/logs/uart/uart_<port>.log`; to watch it from another terminal
  (several can watch at once):

  ```powershell
  Get-Content -Wait -Tail 50 -Encoding UTF8 "$env:USERPROFILE\.vivado_mcp\logs\uart\uart_COM3.log"
  ```

  Don't open the COM port in PuTTY / Tera Term at the same time: Windows allows one program
  per port and the server holds it. Repeated lines are collapsed; writing pauses after 10 MB
  per open.
- Needs Vitis (same version as Vivado; found next to Vivado or via `VITIS_BIN`) and, for the
  UART, the `arm` extra: `uv sync --extra arm` (pyserial).

### Simulation and artifact inspection
- `run_simulation`: configure `sim_1`, close a simulation that is still open, launch behavioral or post-synthesis simulation (Vivado 2025.2 syntax), simulate `run_time` (default 1 ms; a `$finish` stops earlier; `all` waits for `$finish`), then report PASS/FAIL words and ERROR lines of the newest simulation only (not the build logs) plus the last simulator output lines. `rerun=false` only parses the logs of the last run. Testbenches go in with `add_sources(kind="sim", top=...)`.
- `list_project_artifacts`, `read_project_artifact`: browse and read bounded files under a project's `.runs` / `.sim` directories (paths cannot escape the project).

### Document search (optional, see "Optional: document search" above)
Read-only search of the `rag/` knowledge base. The tools return matching text with source file and page; they do not generate an answer, the agent does that.
- `search_docs(query, top_k?, source_file?)`: hybrid vector + full-text search merged by weighted reciprocal rank fusion. Falls back to vector-only, with a `note`, when the full-text index is missing.
- `list_docs()`: documents in the database (chunks, page range) and the config in use.
- `read_doc_page(source_file, page_number)`: all stored text of one page, to read around a hit.

New documents ingested with `vivado-docs` are visible on the next call without restarting the server.

### Per-project command logging
- `project_history(project?)`: logged commands of a project; without a project, the list of projects. The project is set automatically by `create_soc_project` / `open_soc_project` (and detected from `open_project` / `create_project` in raw Tcl).

## Files and logs

Everything lives under `~/.vivado_mcp/logs/` (override with `VIVADO_MCP_LOG_DIR`):

- `console/vivado_<time>_<port>.log`: Vivado's full transcript for the session.
- `projects/<project>/<project>_history.jsonl`: every command, status, duration, output and console.
- `projects/<project>/<project>_journal.tcl`: replayable script of the successful commands.
- `native_session.json`: host/port/token of the running session, used to re-attach (treat like a password; delete it if you want to force a fresh launch).

Projects are detected automatically from `open_project` / `create_project`, or set with `project=`.

## Environment variables

| variable | purpose |
|---|---|
| `VIVADO_BAT_PATH` | path to `vivado.bat` |
| `VIVADO_SHOW_WINDOW` | `1` = visible Vivado console by default |
| `VIVADO_MCP_LOG_DIR` | where logs and the attach state file are kept |
| `VIVADO_TCL_SERVER_HOST` / `_PORT` | loopback address of the Tcl server (default `127.0.0.1:9877`) |
| `VIVADO_MCP_RAG_CONFIG` | document-search config file or folder (default `rag/config.yaml`) |

The token (`VIVADO_TCL_SERVER_TOKEN`) is generated per session and passed to Vivado automatically.

## Development

```bash
uv sync --group dev
uv run ruff check .
uv run pytest
```

`tests/test_native_protocol.py` runs the real Tcl server under `tclsh` through a fake
`vivado` launcher; it is skipped on Windows or where `tclsh` is missing.

## Troubleshooting

- `Vivado executable not found`: set `VIVADO_BAT_PATH` or pass `vivado_path` to `start_session`.
- `127.0.0.1:9877 is already in use ...`: an older Vivado server (without token support) or another program holds the port. Close that Vivado or pass another `port`.
- Attach keeps failing: delete `~/.vivado_mcp/logs/native_session.json`; a stale entry is normally removed automatically.
- `console` is empty: check `session_status().console_log` exists and is growing; if Vivado was started some other way (without `-log`), only `result` and `error` are available.
- Import errors for `mcp.*` in the editor: run `uv sync` and select the project virtual environment.
