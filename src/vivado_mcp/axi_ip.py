"""Turn a user HDL module into a packaged AXI4-Lite peripheral (custom IP) without hand-editing.

The Vivado "Create and Package New IP" wizard generates an AXI-Lite template that the user then
edits by hand (add ports, replace `reg_data_out <= slv_regN`, instantiate the logic). Here the
user instead gives a port map and this module generates the whole top level:

    <name>_v1_0.v   AXI4-Lite slave (s00_axi_* ports, inferred by the IP packager as S00_AXI)
                    with `num_regs` 32-bit registers, the user module instantiated inside it
    <name>_regs.h   C header with the register offsets for software

Port map targets (`connections`, user-module port -> target):

    clk               AXI clock (s00_axi_aclk)
    resetn / reset    AXI reset, active low / active high
    regN              input port:  driven by register N (software writes it)
                      output port: register N reads it back (software reads it)
    regN[hi:lo]       same, on a bit slice (pack several signals in one register)
    regN_wr           input port: 1-cycle pulse when software writes register N
    regN_rd           input port: 1-cycle pulse when software reads register N
    external          becomes a port of the IP (pin to the outside world, make_external later)
    const:<value>     input port tied to a Verilog constant, e.g. const:1'b0
    open              output port left unconnected

Ports named clk/clock/aclk, rst_n/resetn/aresetn/rstn and rst/reset are mapped automatically.
Register read rule: a register with any output port mapped to it reads back ONLY those bits
(others read 0); otherwise it reads back what software last wrote.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_IP_NAME = re.compile(r"^[a-z][a-z0-9_]{1,40}$")
AUTO_CLOCK = {"clk", "clock", "aclk", "i_clk", "clk_i"}
AUTO_RESETN = {"rst_n", "resetn", "aresetn", "rstn", "reset_n", "nreset", "i_rst_n"}
AUTO_RESET = {"rst", "reset", "i_rst", "rst_i"}


class AxiIpError(ValueError):
    pass


@dataclass
class Port:
    name: str
    direction: str  # input | output | inout
    width: int


# --------------------------------------------------------------------------- HDL parsing


def _strip_comments(text: str, vhdl: bool) -> str:
    if vhdl:
        return re.sub(r"--[^\n]*", "", text)
    text = re.sub(r"/\*.*?\*/", " ", text, flags=re.S)
    return re.sub(r"//[^\n]*", "", text)


def _eval_width(expr: str, params: dict[str, int], port: str) -> int:
    """Width of `[a:b]` (Verilog) or `a downto b` (VHDL); parameters with integer defaults allowed."""
    m = re.fullmatch(r"\s*(.+?)\s*(?::|\bdownto\b|\bto\b)\s*(.+?)\s*", expr, flags=re.I)
    if not m:
        raise AxiIpError(f"cannot read the width of port {port!r}: [{expr}]")
    vals = []
    for side in m.groups():
        s = side
        for k, v in params.items():
            s = re.sub(rf"\b{re.escape(k)}\b", str(v), s)
        if not re.fullmatch(r"[0-9+\-*/() ]+", s):
            raise AxiIpError(
                f"cannot evaluate the width of port {port!r} ({expr}). Pass it in port_widths, "
                f'e.g. {{"{port}": 8}}.'
            )
        vals.append(int(eval(s.replace("/", "//"), {"__builtins__": {}})))  # digits/operators only
    return abs(vals[0] - vals[1]) + 1


def _verilog_params(text: str) -> dict[str, int]:
    params: dict[str, int] = {}
    for name, value in re.findall(
        r"\b(?:parameter|localparam)\b(?:\s+(?:integer|int|logic|bit))?(?:\s*\[[^\]]*\])?\s+"
        r"([A-Za-z_]\w*)\s*=\s*(\d+)",
        text,
    ):
        params.setdefault(name, int(value))
    return params


def _parse_verilog(text: str, top: str) -> list[Port]:
    text = _strip_comments(text, vhdl=False)
    m = re.search(rf"\bmodule\s+{re.escape(top)}\b(.*?)\bendmodule\b", text, flags=re.S)
    if not m:
        raise AxiIpError(f"module {top!r} not found in the HDL files")
    body = m.group(1)
    params = _verilog_params(body)
    # Skip the parameter list #( ... ) and take the port list ( ... );
    i = 0
    if body.lstrip().startswith("#"):
        i = body.index("(")
        depth = 0
        for j in range(i, len(body)):
            depth += body[j] == "("
            depth -= body[j] == ")"
            if depth == 0:
                i = j + 1
                break
    start = body.find("(", i)
    semi = body.find(";", i)
    header, rest = "", body
    if start != -1 and (semi == -1 or start < semi):
        depth = 0
        for j in range(start, len(body)):
            depth += body[j] == "("
            depth -= body[j] == ")"
            if depth == 0:
                header, rest = body[start + 1 : j], body[j + 1 :]
                break
    decl = re.compile(
        r"^\s*(input|output|inout)\b\s*(?:wire|reg|logic|var|bit|tri)?\s*(?:wire|reg|logic)?\s*"
        r"(?:signed|unsigned)?\s*(\[[^\]]*\])?\s*(.*)$",
        flags=re.S,
    )
    ports: list[Port] = []
    items = [s.strip() for s in header.split(",") if s.strip()]
    ansi = any(re.match(r"\s*(input|output|inout)\b", s) for s in items)
    if ansi:
        direction, width = "", 1
        for item in items:
            dm = decl.match(item)
            if dm:
                direction = dm.group(1)
                width = _eval_width(dm.group(2)[1:-1], params, dm.group(3)) if dm.group(2) else 1
                name = dm.group(3)
            else:
                name = item  # continuation: "input [3:0] a, b"
            name = re.sub(r"\[.*$|=.*$", "", name).strip()
            if not _IDENT.match(name) or not direction:
                raise AxiIpError(f"cannot parse port declaration {item!r} of module {top!r}")
            ports.append(Port(name, direction, width))
        return ports
    # Non-ANSI: names in the header, directions in the body.
    names = [re.sub(r"\[.*$", "", s).strip() for s in items]
    found: dict[str, Port] = {}
    for stmt in rest.split(";"):
        dm = decl.match(stmt)
        if not dm:
            continue
        for name in dm.group(3).split(","):
            name = re.sub(r"\[.*$|=.*$", "", name).strip()
            if name:
                width = _eval_width(dm.group(2)[1:-1], params, name) if dm.group(2) else 1
                found[name] = Port(name, dm.group(1), width)
    missing = [n for n in names if n not in found]
    if missing:
        raise AxiIpError(f"no direction found for ports {missing} of module {top!r}")
    return [found[n] for n in names]


def _parse_vhdl(text: str, top: str) -> list[Port]:
    text = _strip_comments(text, vhdl=True)
    m = re.search(rf"\bentity\s+{re.escape(top)}\s+is(.*?)\bend\b", text, flags=re.S | re.I)
    if not m:
        raise AxiIpError(f"entity {top!r} not found in the HDL files")
    ent = m.group(1)
    params = {
        k: int(v)
        for k, v in re.findall(r"(\w+)\s*:\s*(?:integer|natural|positive)\s*:=\s*(\d+)", ent, re.I)
    }
    pm = re.search(r"\bport\s*\((.*)\)\s*;", ent, flags=re.S | re.I)
    if not pm:
        raise AxiIpError(f"no port list in entity {top!r}")
    ports: list[Port] = []
    for decl in pm.group(1).split(";"):
        dm = re.match(
            r"\s*([\w\s,]+?)\s*:\s*(in|out|inout|buffer)\s+(\w+)\s*(?:\((.*)\))?\s*(?::=.*)?$",
            decl.strip(),
            flags=re.S | re.I,
        )
        if not dm:
            if decl.strip():
                raise AxiIpError(f"cannot parse VHDL port declaration {decl.strip()!r}")
            continue
        names, direction, typ, rng = dm.groups()
        direction = {"in": "input", "out": "output", "buffer": "output"}.get(
            direction.lower(), "inout"
        )
        if rng:
            width = _eval_width(rng, params, names)
        elif typ.lower() in {"std_logic", "std_ulogic", "bit"}:
            width = 1
        else:
            raise AxiIpError(
                f"port type {typ!r} of {names.strip()!r} is not supported; use std_logic(_vector)"
            )
        for n in names.split(","):
            ports.append(Port(n.strip(), direction, width))
    return ports


def parse_ports(files: list[Path], top: str, widths: dict[str, int] | None = None) -> list[Port]:
    """Find `top` in the files (Verilog/SystemVerilog/VHDL) and return its ports."""
    errors = []
    for f in files:
        text = f.read_text(encoding="utf-8", errors="replace")
        vhdl = f.suffix.lower() in {".vhd", ".vhdl"}
        pattern = (
            rf"\bentity\s+{re.escape(top)}\s+is\b" if vhdl else rf"\bmodule\s+{re.escape(top)}\b"
        )
        if not re.search(pattern, _strip_comments(text, vhdl), flags=re.I if vhdl else 0):
            continue
        try:
            ports = _parse_vhdl(text, top) if vhdl else _parse_verilog(text, top)
        except AxiIpError as exc:
            if not widths:
                raise
            errors.append(str(exc))
            continue
        for p in ports:
            if widths and p.name in widths:
                p.width = int(widths[p.name])
        return ports
    if errors:
        raise AxiIpError("; ".join(errors))
    raise AxiIpError(f"top module/entity {top!r} not found in: {[f.name for f in files]}")


# --------------------------------------------------------------------------- wrapper generation

_TARGET = re.compile(r"^reg(\d+)(?:\[(\d+)(?::(\d+))?\])?$")


def _slice(target: str, port: Port, num_regs: int) -> tuple[int, int, int]:
    m = _TARGET.match(target)
    assert m
    reg = int(m.group(1))
    if reg >= num_regs:
        raise AxiIpError(
            f"{port.name} -> {target}: register {reg} does not exist (num_regs={num_regs})"
        )
    if m.group(2) is None:
        lo, hi = 0, port.width - 1
    else:
        hi = int(m.group(2))
        lo = int(m.group(3)) if m.group(3) is not None else hi
        if hi < lo:
            hi, lo = lo, hi
        if hi - lo + 1 != port.width:
            raise AxiIpError(f"{port.name} is {port.width} bits but {target} is {hi - lo + 1} bits")
    if hi > 31:
        raise AxiIpError(f"{port.name} -> {target}: registers are 32 bits (bit {hi} > 31)")
    return reg, hi, lo


def resolve_connections(
    ports: list[Port], connections: dict[str, str], num_regs: int
) -> dict[str, str]:
    """Validate the port map and fill in clock/reset defaults. Returns port -> target."""
    by_name = {p.name: p for p in ports}
    unknown = [k for k in connections if k not in by_name]
    if unknown:
        raise AxiIpError(
            f"connections name ports that the module does not have: {unknown}. "
            f"Module ports: {[p.name for p in ports]}"
        )
    out: dict[str, str] = {}
    for p in ports:
        target = (connections.get(p.name) or "").strip()
        low = p.name.lower()
        if not target and p.direction == "input" and p.width == 1:
            if low in AUTO_CLOCK:
                target = "clk"
            elif low in AUTO_RESETN:
                target = "resetn"
            elif low in AUTO_RESET:
                target = "reset"
        if not target:
            continue
        out[p.name] = target
    missing = [p for p in ports if p.name not in out]
    if missing:
        raise AxiIpError(
            "every port needs a target. Unmapped: "
            + ", ".join(f"{p.name} ({p.direction} {p.width} bit)" for p in missing)
            + ". Targets: clk, resetn, reset, regN, regN[hi:lo], regN_wr, regN_rd, external, "
            "const:<value>, open."
        )
    used_bits: dict[int, set[int]] = {}
    for p in ports:
        t = out[p.name]
        if p.direction == "inout" and t != "external":
            raise AxiIpError(f"inout port {p.name} can only be 'external'")
        if t in {"clk", "resetn", "reset"} or re.fullmatch(r"reg\d+_(wr|rd)", t):
            if p.direction != "input" or p.width != 1:
                raise AxiIpError(f"{p.name} -> {t}: needs a 1-bit input port")
            if t.startswith("reg") and int(t[3:].split("_")[0]) >= num_regs:
                raise AxiIpError(f"{p.name} -> {t}: register does not exist (num_regs={num_regs})")
        elif _TARGET.match(t):
            reg, hi, lo = _slice(t, p, num_regs)
            if p.direction == "output":
                bits = set(range(lo, hi + 1))
                if used_bits.setdefault(reg, set()) & bits:
                    raise AxiIpError(f"{p.name} -> {t}: overlaps another output in register {reg}")
                used_bits[reg] |= bits
        elif t.startswith("const:"):
            if p.direction != "input" or not t[6:].strip():
                raise AxiIpError(f"{p.name} -> {t}: const is only for input ports")
        elif t == "open":
            if p.direction != "output":
                raise AxiIpError(f"{p.name} -> open: only output ports can be left open")
        elif t != "external":
            raise AxiIpError(f"{p.name} -> {t!r}: unknown target")
    return out


def _range(width: int) -> str:
    return f"[{width - 1}:0] " if width > 1 else ""


def generate_wrapper(
    name: str,
    top: str,
    ports: list[Port],
    conn: dict[str, str],
    num_regs: int,
    parameters: dict[str, str] | None = None,
) -> str:
    aw = max(num_regs - 1, 1).bit_length() + 2
    ext = [p for p in ports if conn[p.name] == "external"]
    lines = [
        "// Generated by vivado-mcp create_axi_ip. Edit the user module, not this file.",
        "`timescale 1ns / 1ps",
        f"module {name}_v1_0 #(",
        "    parameter integer C_S00_AXI_DATA_WIDTH = 32,",
        f"    parameter integer C_S00_AXI_ADDR_WIDTH = {aw}",
        ") (",
    ]
    for p in ext:
        kind = "wire"
        lines.append(f"    {p.direction} {kind} {_range(p.width)}{p.name},")
    lines += [
        "    input  wire s00_axi_aclk,",
        "    input  wire s00_axi_aresetn,",
        "    input  wire [C_S00_AXI_ADDR_WIDTH-1:0] s00_axi_awaddr,",
        "    input  wire [2:0] s00_axi_awprot,",
        "    input  wire s00_axi_awvalid,",
        "    output wire s00_axi_awready,",
        "    input  wire [C_S00_AXI_DATA_WIDTH-1:0] s00_axi_wdata,",
        "    input  wire [(C_S00_AXI_DATA_WIDTH/8)-1:0] s00_axi_wstrb,",
        "    input  wire s00_axi_wvalid,",
        "    output wire s00_axi_wready,",
        "    output wire [1:0] s00_axi_bresp,",
        "    output reg  s00_axi_bvalid,",
        "    input  wire s00_axi_bready,",
        "    input  wire [C_S00_AXI_ADDR_WIDTH-1:0] s00_axi_araddr,",
        "    input  wire [2:0] s00_axi_arprot,",
        "    input  wire s00_axi_arvalid,",
        "    output wire s00_axi_arready,",
        "    output reg  [C_S00_AXI_DATA_WIDTH-1:0] s00_axi_rdata,",
        "    output wire [1:0] s00_axi_rresp,",
        "    output reg  s00_axi_rvalid,",
        "    input  wire s00_axi_rready",
        ");",
        f"    localparam integer NUM_REGS = {num_regs};",
        "    localparam integer LSB = 2;",
        "    wire clk = s00_axi_aclk;",
        "    wire resetn = s00_axi_aresetn;",
        "",
        "    // ---------------- AXI4-Lite slave: registers, write and read channels",
        "    reg [31:0] slv_reg [0:NUM_REGS-1];",
        "    reg [NUM_REGS-1:0] wr_pulse, rd_pulse;",
        "    reg aw_got, w_got;",
        "    reg [C_S00_AXI_ADDR_WIDTH-1:0] aw_addr;",
        "    reg [31:0] w_data;",
        "    reg [3:0] w_strb;",
        "    wire [C_S00_AXI_ADDR_WIDTH-LSB-1:0] w_idx = aw_addr[C_S00_AXI_ADDR_WIDTH-1:LSB];",
        "    wire [C_S00_AXI_ADDR_WIDTH-LSB-1:0] r_idx = s00_axi_araddr[C_S00_AXI_ADDR_WIDTH-1:LSB];",
        "    assign s00_axi_awready = ~aw_got;",
        "    assign s00_axi_wready  = ~w_got;",
        "    assign s00_axi_bresp   = 2'b00;",
        "    assign s00_axi_arready = ~s00_axi_rvalid;",
        "    assign s00_axi_rresp   = 2'b00;",
        "    integer i, b;",
        "    always @(posedge clk) begin",
        "        wr_pulse <= {NUM_REGS{1'b0}};",
        "        if (!resetn) begin",
        "            aw_got <= 1'b0; w_got <= 1'b0; s00_axi_bvalid <= 1'b0;",
        "            for (i = 0; i < NUM_REGS; i = i + 1) slv_reg[i] <= 32'd0;",
        "        end else begin",
        "            if (s00_axi_awvalid && !aw_got) begin aw_got <= 1'b1; aw_addr <= s00_axi_awaddr; end",
        "            if (s00_axi_wvalid && !w_got) begin",
        "                w_got <= 1'b1; w_data <= s00_axi_wdata; w_strb <= s00_axi_wstrb;",
        "            end",
        "            if (s00_axi_bvalid && s00_axi_bready) s00_axi_bvalid <= 1'b0;",
        "            if (aw_got && w_got && !s00_axi_bvalid) begin",
        "                for (b = 0; b < 4; b = b + 1)",
        "                    if (w_strb[b]) slv_reg[w_idx][b*8 +: 8] <= w_data[b*8 +: 8];",
        "                wr_pulse[w_idx] <= 1'b1;",
        "                aw_got <= 1'b0; w_got <= 1'b0; s00_axi_bvalid <= 1'b1;",
        "            end",
        "        end",
        "    end",
        "",
    ]
    # Read-back values: output ports mapped to a register replace its software value.
    readers: dict[int, list[str]] = {}
    for p in ports:
        t = conn[p.name]
        if p.direction == "output" and _TARGET.match(t):
            reg, hi, lo = _slice(t, p, num_regs)
            readers.setdefault(reg, []).append(
                f"(32'd0 | ({{{{{32 - p.width}{{1'b0}}}}, u_{p.name}}} << {lo}))"
                if p.width < 32
                else f"u_{p.name}"
            )
    lines.append("    reg [31:0] rd_value;")
    lines.append("    always @(*) begin")
    lines.append("        case (r_idx)")
    for r in range(num_regs):
        val = " | ".join(readers[r]) if r in readers else f"slv_reg[{r}]"
        lines.append(f"            {r}: rd_value = {val};")
    lines += [
        "            default: rd_value = 32'd0;",
        "        endcase",
        "    end",
        "    always @(posedge clk) begin",
        "        rd_pulse <= {NUM_REGS{1'b0}};",
        "        if (!resetn) begin",
        "            s00_axi_rvalid <= 1'b0; s00_axi_rdata <= 32'd0;",
        "        end else if (s00_axi_arvalid && !s00_axi_rvalid) begin",
        "            s00_axi_rvalid <= 1'b1; s00_axi_rdata <= rd_value; rd_pulse[r_idx] <= 1'b1;",
        "        end else if (s00_axi_rvalid && s00_axi_rready) begin",
        "            s00_axi_rvalid <= 1'b0;",
        "        end",
        "    end",
        "",
        f"    // ---------------- user logic: {top}",
    ]
    # Signals for every non-external port.
    pins = []
    for p in ports:
        t = conn[p.name]
        if t == "external":
            pins.append((p.name, p.name))
            continue
        sig = f"u_{p.name}"
        lines.append(f"    wire {_range(p.width)}{sig};")
        if p.direction == "input":
            if t == "clk":
                src = "clk"
            elif t == "resetn":
                src = "resetn"
            elif t == "reset":
                src = "~resetn"
            elif t.startswith("const:"):
                src = t[6:].strip()
            elif re.fullmatch(r"reg\d+_wr", t):
                src = f"wr_pulse[{int(t[3:-3])}]"
            elif re.fullmatch(r"reg\d+_rd", t):
                src = f"rd_pulse[{int(t[3:-3])}]"
            else:
                reg, hi, lo = _slice(t, p, num_regs)
                src = f"slv_reg[{reg}][{hi}:{lo}]" if hi != lo else f"slv_reg[{reg}][{lo}]"
            lines.append(f"    assign {sig} = {src};")
        pins.append((p.name, sig))
    params = ""
    if parameters:
        params = " #(" + ", ".join(f".{k}({v})" for k, v in parameters.items()) + ")"
    lines.append(f"    {top}{params} user_logic (")
    lines.append(",\n".join(f"        .{n}({s})" for n, s in pins))
    lines.append("    );")
    lines.append("endmodule")
    return "\n".join(lines) + "\n"


def generate_header(name: str, ports: list[Port], conn: dict[str, str], num_regs: int) -> str:
    up = name.upper()
    lines = [
        f"/* Generated by vivado-mcp create_axi_ip: register map of the {name} AXI4-Lite IP.",
        " * Base address: XPAR_<INSTANCE>_BASEADDR (or ..._S00_AXI_BASEADDR) in xparameters.h,",
        " * e.g. read with Xil_In32(base + OFFSET) from xil_io.h. */",
        f"#ifndef {up}_REGS_H",
        f"#define {up}_REGS_H",
        "",
    ]
    for r in range(num_regs):
        uses = [
            f"{p.name} ({p.direction}, {conn[p.name]})"
            for p in ports
            if _TARGET.match(conn[p.name])
            and _slice(conn[p.name], p, num_regs)[0] == r
            or re.fullmatch(rf"reg{r}_(wr|rd)", conn[p.name])
        ]
        lines.append(
            f"#define {up}_REG{r}_OFFSET 0x{r * 4:02X}U"
            + (f"  /* {'; '.join(uses)} */" if uses else "")
        )
    for p in ports:
        t = conn[p.name]
        if _TARGET.match(t):
            reg, hi, lo = _slice(t, p, num_regs)
            pn = re.sub(r"\W", "_", p.name).upper()
            lines.append(f"#define {up}_{pn}_OFFSET 0x{reg * 4:02X}U")
            lines.append(f"#define {up}_{pn}_SHIFT {lo}U")
            lines.append(f"#define {up}_{pn}_MASK 0x{((1 << p.width) - 1) << lo:08X}U")
    lines += ["", f"#endif /* {up}_REGS_H */", ""]
    return "\n".join(lines)


def check_ip_name(name: str) -> str:
    name = (name or "").strip()
    if not _IP_NAME.match(name):
        raise AxiIpError(
            f"IP name {name!r}: use 2-41 lowercase letters, digits or '_', starting with a letter"
        )
    return name


NUM_REGS = (4, 8, 16, 32, 64)
_HDL_SUFFIXES = {".v", ".sv", ".vh", ".svh", ".vhd", ".vhdl"}


@dataclass
class PreparedIp:
    name: str
    ip_dir: Path
    ports: list[Port]
    connections: dict[str, str]
    header: Path
    wrapper: Path


def prepare_ip(
    name: str,
    hdl_files: list[str],
    top_module: str,
    connections: dict[str, str] | None,
    ip_repo: str,
    num_regs: int = 4,
    version: str = "1.0",
    parameters: dict[str, object] | None = None,
    port_widths: dict[str, int] | None = None,
) -> PreparedIp:
    """Validate everything and write <ip_repo>/<name>_<version>/{hdl/*, sw/<name>_regs.h}."""
    name = check_ip_name(name)
    if not _IDENT.match(top_module or ""):
        raise AxiIpError(f"top_module must be a module/entity name, got {top_module!r}")
    if num_regs not in NUM_REGS:
        raise AxiIpError(f"num_regs must be one of {NUM_REGS}")
    if not re.fullmatch(r"\d+\.\d+", version or ""):
        raise AxiIpError("version must look like 1.0")
    repo = Path(ip_repo).expanduser()
    if not repo.is_absolute():
        raise AxiIpError(f"ip_repo must be an absolute path: {ip_repo}")
    files = []
    for f in hdl_files or []:
        p = Path(f).expanduser()
        if not p.is_absolute() or not p.is_file():
            raise AxiIpError(f"HDL file not found (absolute path needed): {f}")
        if p.suffix.lower() not in _HDL_SUFFIXES:
            raise AxiIpError(f"not an HDL file (.v/.sv/.vhd): {p}")
        files.append(p)
    if not files:
        raise AxiIpError("hdl_files is empty")
    if len({p.name.lower() for p in files}) != len(files):
        raise AxiIpError("two HDL files have the same file name")
    if any(p.stem.lower() == f"{name}_v1_0" for p in files):
        raise AxiIpError(f"an HDL file is named like the generated wrapper {name}_v1_0")
    params = {}
    for k, v in (parameters or {}).items():
        if not _IDENT.match(k) or not re.fullmatch(r"[A-Za-z0-9_'\". ]+", str(v)):
            raise AxiIpError(f"parameter {k}={v!r} is not a simple value")
        params[k] = str(v)
    ports = parse_ports(files, top_module, port_widths)
    conn = resolve_connections(ports, dict(connections or {}), num_regs)

    ip_dir = repo / f"{name}_{version}"
    hdl = ip_dir / "hdl"
    if hdl.exists():
        for old in hdl.iterdir():
            if old.is_file():
                old.unlink()
    hdl.mkdir(parents=True, exist_ok=True)
    for p in files:
        (hdl / p.name).write_bytes(p.read_bytes())
    wrapper = hdl / f"{name}_v1_0.v"
    wrapper.write_text(
        generate_wrapper(name, top_module, ports, conn, num_regs, params), encoding="utf-8"
    )
    sw = ip_dir / "sw"
    sw.mkdir(exist_ok=True)
    header = sw / f"{name}_regs.h"
    header.write_text(generate_header(name, ports, conn, num_regs), encoding="utf-8")
    return PreparedIp(name, ip_dir, ports, conn, header, wrapper)
