"""Zynq SoC hardware flow as Tcl scripts: project -> block design -> peripherals -> build -> XSA.

Each builder returns ONE Tcl script that runs as a normal background job (like hardware.py).
Scripts end with `key=value` lines (parse_kv). Our own failures are Tcl errors starting with
"VMCP: " (hardware.explain_error strips the prefix). Arguments are validated in Python and
handed to Tcl only as brace-quoted words (tcl_word), so no user text is ever evaluated.

Verified on Vivado 2025.2 with the ZedBoard board files (avnet.com:zedboard:part0:1.4):
  * The board store files can be on disk yet unknown to Vivado; setting board.repoPaths to
    %APPDATA%/Xilinx/Vivado/<ver>/xhub/board_store/xilinx_board_store makes get_board_parts
    find them. xhub::install downloads them if missing.
  * processing_system7 + apply_bd_automation (bd_rule:processing_system7, apply_board_preset 1)
    gives the board's DDR/MIO preset; MIO peripherals are CONFIG.PCW_<X>_PERIPHERAL_ENABLE.
  * Board automation (bd_rule:board) takes the plain interface name (Board_Interface {leds_8bits});
    for AXI GPIO, CONFIG.GPIO2_BOARD_INTERFACE must be set first so the GPIO2 pin exists.
  * bd_rule:axi4 with Master /processing_system7_0/M_AXI_GP0 adds the interconnect and reset.
  * launch_runs returns at once (runs are separate processes), so builds never block Tcl.
  * get_property on ipx/xhub objects fails inside lmap (objects become strings): use foreach.
"""

from __future__ import annotations

import re
from pathlib import Path

# Short board names -> (board_part glob, part). The newest matching board part is used.
BOARDS = {
    "zedboard": ("*:zedboard:part0:*", "xc7z020clg484-1"),
    "zc702": ("xilinx.com:zc702:part0:*", "xc7z020clg484-1"),
    "zc706": ("xilinx.com:zc706:part0:*", "xc7z045ffg900-2"),
}

PS_PERIPHERALS = [
    "ENET0", "ENET1", "SD0", "SD1", "UART0", "UART1", "USB0", "USB1", "I2C0", "I2C1",
    "SPI0", "SPI1", "CAN0", "CAN1", "QSPI", "TTC0", "TTC1", "WDT",
]  # fmt: skip

_SIMPLE = re.compile(r"^[A-Za-z0-9_.:/*\-]+$")
_INST = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,60}$")
_PIN = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(/[A-Za-z][A-Za-z0-9_]*)*$")


class SocError(ValueError):
    pass


def tcl_word(value: object) -> str:
    """Quote a value as ONE literal Tcl word (braces; no substitution can happen inside)."""
    text = str(value)
    if "\n" in text or "\r" in text:
        raise SocError(f"value must be a single line: {text!r}")
    depth = 0
    for ch in text:
        depth += ch == "{"
        depth -= ch == "}"
        if depth < 0:
            break
    if depth != 0 or "\\" in text:
        raise SocError(f"value contains characters Tcl cannot take safely: {text!r}")
    return "{" + text + "}"


def tcl_list(values) -> str:
    return "[list " + " ".join(tcl_word(v) for v in values) + "]"


def tcl_dir(path: str, what: str) -> str:
    p = Path(path).expanduser()
    if not p.is_absolute():
        raise SocError(f"{what} must be an absolute path: {path}")
    text = p.as_posix()
    if any(c in text for c in '{}"[]$\\;'):
        raise SocError(f"{what} contains characters Tcl cannot take safely: {text}")
    return text


def check(value: str, pattern: re.Pattern, what: str) -> str:
    value = (value or "").strip()
    if not pattern.match(value):
        raise SocError(f"invalid {what}: {value!r}")
    return value


_PRELUDE = r"""
# vmcp-soc-tool
namespace eval ::vmcp {}
proc ::vmcp::kv {k v} { lappend ::vmcp::r "$k=[string map {\n { } \r {}} $v]" }
proc ::vmcp::need_project {} {
    # get_projects -quiet: current_project with no project logs an ERROR line.
    if {[get_projects -quiet] eq {}} {
        error "VMCP: No project is open. Create one with create_soc_project, or open an\
 existing .xpr with open_soc_project."
    }
    return [current_project]
}
proc ::vmcp::bd {{name {}}} {
    ::vmcp::need_project
    if {$name ne {}} {
        set f [get_files -quiet $name.bd]
        if {$f eq {}} { error "VMCP: Block design '$name' does not exist. Run create_zynq_system first." }
        if {[get_bd_designs -quiet $name] eq {}} { open_bd_design $f }
        current_bd_design [get_bd_designs $name]
        return [current_bd_design]
    }
    # current_bd_design with no open design logs "ERROR: [BD 5-104]" even inside catch.
    set d {}
    if {[get_bd_designs -quiet] ne {}} { catch {set d [current_bd_design -quiet]} }
    if {$d eq {}} {
        set fs [get_files -quiet *.bd]
        if {[llength $fs] == 0} { error "VMCP: The project has no block design. Run create_zynq_system first." }
        open_bd_design [lindex $fs 0]
        set d [current_bd_design]
    }
    return $d
}
proc ::vmcp::ps {} {
    set c [get_bd_cells -quiet -filter {VLNV =~ "*:processing_system7:*"}]
    if {$c eq {}} { error "VMCP: No Zynq processing_system7 in the block design. Run create_zynq_system first." }
    return [lindex $c 0]
}
proc ::vmcp::board_repo {} {
    set ver [version -short]
    set store [file join $::env(APPDATA) Xilinx Vivado $ver xhub board_store xilinx_board_store]
    set paths [get_param board.repoPaths]
    if {[file isdirectory $store] && [lsearch -exact $paths $store] < 0} {
        lappend paths $store
        set_param board.repoPaths $paths
    }
}
proc ::vmcp::newest_board_part {pattern} {
    # Newest revision wins (avnet zedboard 1.4 over digilentinc 1.1), not the vendor name.
    set best {}
    foreach bp [get_board_parts -quiet $pattern] {
        lappend best [list [lindex [split $bp :] end] $bp]
    }
    return [lindex [lsort -dictionary -index 0 $best] end 1]
}
proc ::vmcp::find_board_part {pattern} {
    set bp [::vmcp::newest_board_part $pattern]
    if {$bp ne {}} { return $bp }
    ::vmcp::board_repo
    set bp [::vmcp::newest_board_part $pattern]
    if {$bp ne {}} { return $bp }
    # Not on disk: download from the AMD board store (xhub).
    set short [lindex [split $pattern :] 1]
    xhub::refresh_catalog [xhub::get_xstores xilinx_board_store]
    set items {}
    foreach i [xhub::get_xitems -quiet *:$short:*] { lappend items $i }
    if {$items eq {}} { error "VMCP: Board '$short' is not in the AMD board store." }
    xhub::install [xhub::get_xitems [lindex [lsort -dictionary $items] end]]
    ::vmcp::board_repo
    set bp [::vmcp::newest_board_part $pattern]
    if {$bp eq {}} { error "VMCP: Installed board files for '$short' but Vivado does not list the board part." }
    return $bp
}
proc ::vmcp::ipdef {name} {
    if {[string first : $name] >= 0} {
        set d [get_ipdefs -all -quiet $name]
        if {$d eq {}} { set d [get_ipdefs -all -quiet $name:*] }
    } else {
        set d [get_ipdefs -all -quiet -filter "NAME == $name"]
        if {$d eq {}} { set d [get_ipdefs -all -quiet *:$name:*] }
        if {$d eq {}} { set d [get_ipdefs -all -quiet *$name*] }
    }
    set d [lsort -dictionary $d]
    if {[llength $d] == 0} {
        error "VMCP: No IP matches '$name'. For a custom/lab IP add its folder with ip_repo=<path>;\
 for Xilinx IP use the catalog name (e.g. axi_gpio, axi_timer, axi_uartlite)."
    }
    # Several versions of one IP: take the newest. Different IPs: ask.
    set names {}
    foreach x $d { lappend names [join [lrange [split $x :] 0 2] :] }
    if {[llength [lsort -unique $names]] > 1} {
        error "VMCP: '$name' matches several IPs: [lsort -unique $names]. Pass the exact name."
    }
    return [lindex $d end]
}
proc ::vmcp::added {now before} {
    foreach x $now { if {[lsearch -exact $before $x] < 0} { return $x } }
    return {}
}
proc ::vmcp::cell_summary {c} {
    set out {}
    foreach p [get_bd_intf_pins -quiet -of $c] {
        set conn [expr {[get_bd_intf_nets -quiet -of $p] ne {} ? "connected" : "unconnected"}]
        lappend out "[file tail $p]:intf:[get_property MODE $p]:$conn"
    }
    foreach p [get_bd_pins -quiet -of $c] {
        if {[get_property INTF $p] eq "TRUE"} { continue }
        set conn [expr {[get_bd_nets -quiet -of $p] ne {} ? "connected" : "unconnected"}]
        set w [expr {[get_property LEFT $p] eq {} ? 1 : abs([get_property LEFT $p]-[get_property RIGHT $p])+1}]
        lappend out "[file tail $p]:[get_property DIR $p]:$w:$conn"
    }
    return [join $out ,]
}
proc ::vmcp::xdc_tokens {key} {
    # get_ports patterns on the XDC lines that set $key (PACKAGE_PIN or IOSTANDARD).
    set out {}
    foreach f [get_files -quiet -of [get_filesets constrs_1] -filter {FILE_TYPE == XDC}] {
        if {[catch {open $f} ch]} { continue }
        set text [read $ch]
        close $ch
        foreach line [split $text \n] {
            set line [string trim $line]
            if {[string index $line 0] eq "#" || [string first $key $line] < 0} { continue }
            foreach {all arg} [regexp -all -inline {get_ports\s+(\{[^\}]*\}|[^\s\]\}]+)} $line] {
                if {[catch {set toks [string trim $arg "{}"]; llength $toks}]} { continue }
                foreach t $toks { lappend out $t }
            }
        }
    }
    return $out
}
proc ::vmcp::covered {name idxs tokens} {
    # Bits of port $name (indices $idxs, {} = scalar -> "-") matched by the get_ports patterns.
    set hit {}
    foreach t $tokens {
        if {[regexp {^(.*)\[([^\]]*)\]$} $t -> b i]} {
            if {![string match $b $name]} { continue }
            foreach x $idxs { if {[string match $i $x]} { lappend hit $x } }
        } elseif {[string match $t $name]} {
            if {$idxs eq {}} { lappend hit - } else { set hit [concat $hit $idxs] }
        }
    }
    return [lsort -unique $hit]
}
proc ::vmcp::port_idxs {p} {
    set l [get_property LEFT $p]
    if {$l eq {}} { return {} }
    set r [get_property RIGHT $p]
    set out {}
    for {set i [expr {min($l,$r)}]} {$i <= max($l,$r)} {incr i} { lappend out $i }
    return $out
}
proc ::vmcp::top_ports {} {
    # Ports of the HDL wrapper ({name idxs board}). make_wrapper turns every x_i/x_o/x_t triple
    # of an interface port into one inout x_io (IOBUF); other ports keep their names.
    set board {}
    foreach p [get_bd_intf_ports -quiet] {
        foreach ip [get_bd_intf_pins -quiet -of [get_bd_intf_nets -quiet -of $p]] {
            set c [get_bd_cells -quiet -of $ip]
            set k CONFIG.[string toupper [file tail $ip]]_BOARD_INTERFACE
            if {$c ne {} && [lsearch -exact [list_property $c] $k] >= 0} {
                set v [get_property $k $c]
                if {$v ne {} && $v ne "Custom"} { lappend board [file tail $p]_ }
            }
        }
    }
    set ports [dict create]
    foreach p [get_bd_ports -quiet] { dict set ports [file tail $p] $p }
    set out {}
    set done {}
    foreach n [lsort [dict keys $ports]] {
        if {[string match DDR_* $n] || [string match FIXED_IO_* $n]} { continue }
        set name $n
        set p [dict get $ports $n]
        if {[regexp {^(.*)_[iot]$} $n -> base] && [dict exists $ports ${base}_i]
            && [dict exists $ports ${base}_o] && [dict exists $ports ${base}_t]} {
            set name ${base}_io
            set p [dict get $ports ${base}_i]
        }
        if {[lsearch -exact $done $name] >= 0} { continue }
        lappend done $name
        set b 0
        foreach pre $board { if {[string match $pre* $name]} { set b 1 } }
        lappend out [list $name [::vmcp::port_idxs $p] $b]
    }
    return $out
}
proc ::vmcp::pin_check {{hdl 0}} {
    # kv top_port per top-level port; returns the ports that lack PACKAGE_PIN / IOSTANDARD.
    # hdl 1: the ports of the HDL top (elaborated) instead of the block-design wrapper.
    set recs [expr {$hdl ? [::vmcp::hdl_ports] : [::vmcp::top_ports]}]
    set toks [dict create PACKAGE_PIN [::vmcp::xdc_tokens PACKAGE_PIN] IOSTANDARD [::vmcp::xdc_tokens IOSTANDARD]]
    set missing {}
    foreach rec $recs {
        lassign $rec name idxs board
        set label [expr {$idxs eq {} ? $name : "$name\[[lindex $idxs end]:[lindex $idxs 0]\]"}]
        if {$board} {
            ::vmcp::kv top_port "$label: board interface (pins come from the board files)"
            continue
        }
        set need [expr {$idxs eq {} ? {-} : $idxs}]
        set problems {}
        foreach what {PACKAGE_PIN IOSTANDARD} {
            set have [::vmcp::covered $name $idxs [dict get $toks $what]]
            set miss {}
            foreach x $need { if {[lsearch -exact $have $x] < 0} { lappend miss $x } }
            if {$miss eq {}} { continue }
            if {[llength $miss] == [llength $need]} {
                lappend problems "no $what"
            } else {
                lappend problems "no $what for bits [join $miss ,]"
            }
        }
        if {$problems eq {}} {
            ::vmcp::kv top_port "$label: ok"
        } else {
            ::vmcp::kv top_port "$label: [join $problems {, }]"
            lappend missing $name
        }
    }
    return $missing
}
proc ::vmcp::same_val {a b} {
    if {[string equal -nocase $a $b]} { return 1 }
    if {[string is double -strict $a] && [string is double -strict $b]} { return [expr {$a == $b}] }
    set m {true 1 false 0}
    return [string equal [string map -nocase $m $a] [string map -nocase $m $b]]
}
proc ::vmcp::set_config {c pairs} {
    # Check every name, set all, read back. Vivado only WARNS when it ignores a value (disabled
    # parameter, e.g. fixed by a board interface): then restore the old values and fail.
    set cell [get_property NAME $c]
    set props [list_property $c]
    set old {}
    foreach {k v} $pairs {
        if {[lsearch -exact $props $k] < 0} {
            error "VMCP: '$cell' has no parameter [string range $k 7 end]. See get_design_info(cell=\"$cell\")."
        }
        lappend old $k [get_property $k $c]
    }
    set_property -dict $pairs $c
    set bad {}
    foreach {k v} $pairs {
        set now [get_property $k $c]
        if {![::vmcp::same_val $now $v]} { lappend bad "[string range $k 7 end]=$v (stays $now)" }
    }
    if {$bad eq {}} { return }
    catch {set_property -dict $old $c}
    set msg "VMCP: Vivado did not apply [join $bad {, }] on '$cell' (the parameter is disabled or\
 Vivado chose another value; see the WARNING lines). Nothing was changed."
    foreach p $props {
        if {![string match CONFIG.*_BOARD_INTERFACE $p]} { continue }
        set bv [get_property $p $c]
        if {$bv ne {} && $bv ne "Custom"} {
            append msg " '$cell' is bound to a board interface ([string range $p 7 end]=$bv), which\
 fixes its parameters: put [string range $p 7 end]: \"Custom\" into the same config to set them by hand\
 (then constrain its pins in an .xdc)."
            break
        }
    }
    error $msg
}
proc ::vmcp::txn_begin {} {
    # Save point for a block-design edit: a tool that fails half-way reverts to it.
    set d [current_bd_design]
    save_bd_design $d
    return [list $d [get_files -quiet [get_property NAME $d].bd]]
}
proc ::vmcp::txn_revert {txn} {
    lassign $txn d f
    if {$f eq {}} { return }
    catch {close_bd_design $d}
    catch {open_bd_design $f}
    ::vmcp::kv reverted "block design restored to its state before this call"
}
proc ::vmcp::prune_nets {nets what} {
    # Nets that lost an endpoint: no pin left -> delete it and its ports; one pin and no port
    # left -> delete the dangling net (so the pin can be connected or made external again).
    foreach n $nets {
        if {[catch {set intf [expr {[get_property CLASS $n] eq "bd_intf_net"}]}]} { continue }
        if {$intf} {
            set pins [get_bd_intf_pins -quiet -of $n]
            set ports [get_bd_intf_ports -quiet -of $n]
        } else {
            set pins [get_bd_pins -quiet -of $n]
            set ports [get_bd_ports -quiet -of $n]
        }
        if {$pins eq {}} {
            delete_bd_objs $n
            foreach x $ports {
                delete_bd_objs $x
                ::vmcp::kv removed "port [file tail $x] (was only connected to $what)"
            }
        } elseif {[llength $pins] == 1 && $ports eq {}} {
            delete_bd_objs $n
            ::vmcp::kv removed "net [file tail $n] (dangling at [string trimleft $pins /])"
        }
    }
}
proc ::vmcp::shrink_interconnects {} {
    # An AXI interconnect keeps its master ports after the slave is deleted; unused ports at the
    # END are dropped (NUM_MI), one in the middle stays (validation warns about it).
    foreach ic [get_bd_cells -quiet -filter {VLNV =~ "*:axi_interconnect:*" || VLNV =~ "*:smartconnect:*"}] {
        set n [get_property CONFIG.NUM_MI $ic]
        set n0 $n
        while {$n > 1} {
            set pin [get_bd_intf_pins -quiet $ic/M[format %02d [expr {$n-1}]]_AXI]
            if {$pin ne {} && [get_bd_intf_nets -quiet -of $pin] ne {}} { break }
            incr n -1
        }
        if {$n != $n0} {
            set_property CONFIG.NUM_MI $n $ic
            ::vmcp::kv removed "interconnect [file tail $ic]: unused master ports (NUM_MI $n0 -> $n)"
        }
        for {set i 0} {$i < $n} {incr i} {
            set pin [get_bd_intf_pins -quiet $ic/M[format %02d $i]_AXI]
            if {$pin ne {} && [get_bd_intf_nets -quiet -of $pin] eq {}} {
                ::vmcp::kv note "[file tail $ic]/M[format %02d $i]_AXI is unused (harmless; validation warns)"
            }
        }
    }
}
proc ::vmcp::hdl_ports {} {
    # Ports of the HDL top (no block design): elaborate the RTL (about 10-30 s), read the ports,
    # close that design again.
    set before [get_designs -quiet]
    if {[catch {synth_design -rtl -rtl_skip_mlo -name vmcp_rtl} err]} {
        error "VMCP: The HDL does not elaborate (syntax error or missing module?); see the ERROR\
 lines. Fix the source and try again."
    }
    set ports [dict create]
    foreach p [get_ports -quiet] {
        set n [get_property NAME $p]
        if {[regexp {^(.*)\[(\d+)\]$} $n -> base i]} {
            dict lappend ports $base $i
        } elseif {![dict exists $ports $n]} {
            dict set ports $n {}
        }
    }
    catch {close_design}
    if {$before ne {}} { catch {current_design [lindex $before 0]} }
    set out {}
    foreach n [lsort [dict keys $ports]] { lappend out [list $n [lsort -integer [dict get $ports $n]] 0] }
    return $out
}
proc ::vmcp::addr_lines {} {
    foreach sp [get_bd_addr_spaces -quiet -of [::vmcp::ps]] {
        foreach s [get_bd_addr_segs -quiet -of $sp] {
            set slave [get_bd_addr_segs -quiet -of $s]
            ::vmcp::kv address "[file tail $s]|[get_property OFFSET $s]|[get_property RANGE $s]|$slave"
        }
    }
}
"""


PRELUDE_MARK = "# vmcp-soc-tool"  # first line of every design-tool script (job_status uses it)


def _bd_txn(head: str, body: str) -> str:
    """`head` opens the block design; `body` edits it. On any error the block design is
    reverted to its saved state (no half-done edits) and the error is passed on."""
    return (
        head
        + "set ::vmcp::txn [::vmcp::txn_begin]\n"
        + "if {[catch {\n" + body + "\n} err opts]} { ::vmcp::txn_revert $::vmcp::txn;"
        + ' return -options $opts "$err (Block design unchanged: this call was undone.)" }\n'
    )


def _script(body: str) -> str:
    return (
        _PRELUDE + "set ::vmcp::r {}\napply {{} {\n" + body + "\nreturn [join $::vmcp::r \\n]\n}}\n"
    )


# --------------------------------------------------------------------------- project


def build_create_project(
    project_dir: str,
    name: str,
    board: str = "zedboard",
    part: str = "",
    language: str = "Verilog",
    overwrite: bool = False,
) -> str:
    root = tcl_dir(project_dir, "project_dir")
    name = check(name, _INST, "project name")
    if len(root) + 2 * len(name) > 100:
        raise SocError(
            f"Project path {root}/{name} is too long for Vivado IP generation on Windows (260-character"
            " limit on the deep generated paths). Use a short folder such as C:/work and a short name."
        )
    language = {"verilog": "Verilog", "vhdl": "VHDL"}.get(language.strip().lower())
    if not language:
        raise SocError("language must be Verilog or VHDL")
    board = (board or "").strip()
    if board.lower() in BOARDS:
        pattern, default_part = BOARDS[board.lower()]
    elif board:
        pattern, default_part = check(board, _SIMPLE, "board"), ""
    else:
        pattern, default_part = "", ""
    part = check(part, _SIMPLE, "part") if part else default_part
    if not part and not pattern:
        raise SocError("give a board (e.g. zedboard) or a part (e.g. xc7z020clg484-1)")
    body = f"set dir {tcl_word(root + '/' + name)}\nset name {tcl_word(name)}\n"
    body += r"""
if {![catch {current_project} old]} {
    foreach d [get_bd_designs -quiet] { catch {save_bd_design $d} }
    close_project
    ::vmcp::kv closed_project $old
}
if {[file exists [file join $dir $name.xpr]] && !$OVERWRITE} {
    error "VMCP: Project already exists: [file join $dir $name.xpr]. Open it with\
 open_project, or pass overwrite=true to delete and recreate it."
}
""".replace("$OVERWRITE", "1" if overwrite else "0")
    if pattern:
        body += f"set bp [::vmcp::find_board_part {tcl_word(pattern)}]\n"
        body += "set part [get_property PART_NAME [get_board_parts $bp]]\n"
    else:
        body += "set bp {}\n"
        body += f"set part {tcl_word(part)}\n"
    body += "create_project " + ("-force " if overwrite else "") + "$name $dir -part $part\n"
    body += r"""if {$bp ne {}} { set_property board_part $bp [current_project] }
"""
    body += f"set_property target_language {language} [current_project]\n"
    body += r"""::vmcp::kv project [file join $dir $name.xpr]
::vmcp::kv part $part
::vmcp::kv board_part $bp
if {$bp ne {}} { ::vmcp::kv board_interfaces [get_board_part_interfaces -quiet] }
if {[string length $dir] > 80} {
    ::vmcp::kv warning "Project path is [string length $dir] characters long. Windows limits paths\
 to 260 characters and generated IP paths are deep; prefer a short folder like C:/work/<name>."
}
"""
    return _script(body)


def build_open_project(xpr: str, design: str = "") -> str:
    path = tcl_dir(xpr, "project file")
    if not path.lower().endswith(".xpr"):
        raise SocError(f"project file must be a .xpr: {xpr}")
    body = f"set xpr {tcl_word(path)}\n"
    body += r"""if {![file isfile $xpr]} { error "VMCP: Project file not found: $xpr" }
# Board files first: without board.repoPaths a new session drops the project's board part
# ("[Project 1-5713] Board part ... not found. BoardPart property will be unset").
::vmcp::board_repo
set want [file normalize $xpr]
if {[get_projects -quiet] ne {}} {
    set cur [current_project]
    set curf [file normalize [file join [get_property DIRECTORY $cur] $cur.xpr]]
    if {$curf ne $want} {
        foreach d [get_bd_designs -quiet] { catch {save_bd_design $d} }
        close_project
        ::vmcp::kv closed_project $cur
    } else {
        ::vmcp::kv already_open 1
    }
}
if {[get_projects -quiet] eq {}} { open_project $xpr }
"""
    return _script(body + _design_info_body(design))


# --------------------------------------------------------------------------- block design


def build_create_zynq_system(
    design: str = "system",
    ps_peripherals: list[str] | None = None,
    fclk0_mhz: float = 100.0,
    fabric_interrupts: bool = False,
    ps_config: dict[str, object] | None = None,
) -> str:
    design = check(design, _INST, "design name")
    ps_body = _ps_body(ps_peripherals, fclk0_mhz, True if fabric_interrupts else None, ps_config)
    body = (
        f"set design {tcl_word(design)}\n"
        + r"""
::vmcp::need_project
if {[get_files -quiet $design.bd] ne {}} {
    error "VMCP: Block design '$design' already exists. Use get_design_info to see it, or pick\
 another design name."
}
create_bd_design $design
set ps [create_bd_cell -type ip -vlnv xilinx.com:ip:processing_system7 processing_system7_0]
set preset [expr {[get_property board_part [current_project]] ne {} ? 1 : 0}]
apply_bd_automation -rule xilinx.com:bd_rule:processing_system7 -config [list make_external\
 "FIXED_IO, DDR" apply_board_preset $preset Master Disable Slave Disable] $ps
if {!$preset} { ::vmcp::kv warning "No board part: PS7 has default (not board) DDR/MIO settings." }
"""
    )
    return _script(body + ps_body)


def _ps_body(
    ps_peripherals: list[str] | None,
    fclk0_mhz: float | None,
    fabric_interrupts: bool | None,
    ps_config: dict[str, object] | None,
) -> str:
    """Tcl that applies PS7 settings to $ps (None = leave unchanged), saves and reports."""
    enable: list[str] | None = None
    if ps_peripherals is not None:
        enable = [p.strip().upper() for p in ps_peripherals if p.strip()]
        bad = [p for p in enable if p not in PS_PERIPHERALS]
        if bad:
            raise SocError(f"unknown PS peripherals {bad}. Known: {PS_PERIPHERALS}")
    if fclk0_mhz is not None and not (10 <= float(fclk0_mhz) <= 250):
        raise SocError("fclk0_mhz must be between 10 and 250")
    cfg = {}
    for k, v in (ps_config or {}).items():
        key = k.strip()
        key = key if key.upper().startswith("CONFIG.") else "CONFIG." + key
        cfg[check(key, _SIMPLE, "ps_config key")] = v
    body = "set props [list_property $ps]\n"
    if enable is not None:
        body += f"set enable {tcl_list(enable)}\n"
        body += (
            f"foreach p {tcl_list(PS_PERIPHERALS)} "
            + r"""{
    set key CONFIG.PCW_${p}_PERIPHERAL_ENABLE
    if {[lsearch -exact $props $key] < 0} { continue }
    set_property $key [expr {[lsearch -exact $enable $p] >= 0}] $ps
}
"""
        )
    if fclk0_mhz is not None:
        body += f"set_property CONFIG.PCW_FPGA0_PERIPHERAL_FREQMHZ {float(fclk0_mhz):g} $ps\n"
    if fabric_interrupts is not None:
        v = 1 if fabric_interrupts else 0
        body += f"set_property -dict [list CONFIG.PCW_USE_FABRIC_INTERRUPT {v} CONFIG.PCW_IRQ_F2P_INTR {v}] $ps\n"
    for k in cfg:
        body += f"set key {tcl_word(k)}\n"
        body += r"""if {[lsearch -exact $props $key] < 0} {
    error "VMCP: The PS7 has no parameter $key. Names look like PCW_USE_S_AXI_HP0 (see\
 get_design_info(cell=\"processing_system7_0\", config_filter=\"*HP0*\"))."
}
"""
    if cfg:
        pairs = " ".join(f"{tcl_word(k)} {tcl_word(v)}" for k, v in cfg.items())
        body += f"::vmcp::set_config $ps [list {pairs}]\n"
    body += r"""save_bd_design
set on {}
foreach p [list_property $ps CONFIG.PCW_*_PERIPHERAL_ENABLE] {
    if {[get_property $p $ps] eq 1} { lappend on [string map {CONFIG.PCW_ {} _PERIPHERAL_ENABLE {}} $p] }
}
::vmcp::kv design [current_bd_design]
::vmcp::kv ps_cell $ps
::vmcp::kv ps_peripherals [lsort $on]
::vmcp::kv fclk0_mhz [get_property CONFIG.PCW_FPGA0_PERIPHERAL_FREQMHZ $ps]
::vmcp::kv fabric_interrupts [get_property CONFIG.PCW_USE_FABRIC_INTERRUPT $ps]
if {[lsearch $on UART1] < 0 && [lsearch $on UART0] < 0} {
    ::vmcp::kv warning "No PS UART enabled: printf/xil_printf output will go nowhere."
}
"""
    return body


def build_configure_ps(
    ps_peripherals: list[str] | None = None,
    fclk0_mhz: float | None = None,
    fabric_interrupts: bool | None = None,
    ps_config: dict[str, object] | None = None,
    design: str = "",
) -> str:
    """Change the PS7 of an existing block design (create_zynq_system only creates)."""
    if ps_peripherals is None and fclk0_mhz is None and fabric_interrupts is None and not ps_config:
        raise SocError("nothing to change: give ps_peripherals, fclk0_mhz, fabric_interrupts or ps_config")
    design = check(design, _INST, "design") if design else ""
    head = f"::vmcp::bd {tcl_word(design)}\n" if design else "::vmcp::bd\n"
    body = "set ps [::vmcp::ps]\n"
    body += _ps_body(ps_peripherals, fclk0_mhz, fabric_interrupts, ps_config)
    body += (
        "::vmcp::kv next {Hardware changed: build_hardware, then create_arm_platform(overwrite=true)"
        " and build_arm_app.}\n"
    )
    return _script(_bd_txn(head, body))


def build_modify_design(
    set_config: dict[str, dict[str, object]] | None = None,
    remove: list[str] | None = None,
    design: str = "",
) -> str:
    """Change parameters of existing cells and/or delete cells and external ports."""
    if not set_config and not remove:
        raise SocError("nothing to do: give set_config and/or remove")
    design = check(design, _INST, "design") if design else ""
    head = f"::vmcp::bd {tcl_word(design)}\n" if design else "::vmcp::bd\n"
    body = ""
    for cell, cfg in (set_config or {}).items():
        cell = check(cell.strip("/"), _PIN, "cell")
        if not cfg:
            continue
        pairs = []
        for k, v in cfg.items():
            key = k.strip()
            key = key if key.upper().startswith("CONFIG.") else "CONFIG." + key
            pairs += [tcl_word(check(key, _SIMPLE, "config key")), tcl_word(v)]
        body += f"set cell {tcl_word(cell)}\nset pairs [list {' '.join(pairs)}]\n"
        body += r"""set c [get_bd_cells -quiet /$cell]
if {$c eq {}} { error "VMCP: No cell '$cell' in the block design (see get_design_info)." }
if {[string match "*:processing_system7:*" [get_property VLNV $c]]} {
    error "VMCP: Change the Zynq PS with configure_ps, not modify_design."
}
::vmcp::set_config $c $pairs
foreach {k v} $pairs { ::vmcp::kv changed "$cell [string range $k 7 end]=[get_property $k $c]" }
"""
    for obj in remove or []:
        obj = check(obj.strip("/"), _PIN, "object to remove")
        body += f"set obj {tcl_word(obj)}\n"
        body += r"""set o [get_bd_cells -quiet /$obj]
if {$o ne {}} {
    if {[string match "*:processing_system7:*" [get_property VLNV $o]]} {
        error "VMCP: Refusing to remove the Zynq PS (everything depends on it)."
    }
    # The nets survive the cell: afterwards delete those left without pins (with their
    # external ports) or with a single dangling pin.
    set nets {}
    foreach p [get_bd_pins -quiet -of $o] { foreach n [get_bd_nets -quiet -of $p] { lappend nets $n } }
    foreach p [get_bd_intf_pins -quiet -of $o] {
        foreach n [get_bd_intf_nets -quiet -of $p] { lappend nets $n }
    }
    delete_bd_objs $o
    ::vmcp::kv removed "cell $obj"
    ::vmcp::prune_nets [lsort -unique $nets] $obj
} else {
    set o [get_bd_intf_ports -quiet /$obj]
    set nets [get_bd_intf_nets -quiet -of $o]
    if {$o eq {}} {
        set o [get_bd_ports -quiet /$obj]
        set nets [get_bd_nets -quiet -of $o]
    }
    if {$o eq {}} { error "VMCP: No cell or external port '$obj' in the block design (see get_design_info)." }
    delete_bd_objs $o
    ::vmcp::kv removed "port $obj"
    ::vmcp::prune_nets $nets $obj
}
"""
    if remove:
        body += "::vmcp::shrink_interconnects\n"
    body += r"""assign_bd_address -quiet
save_bd_design
::vmcp::addr_lines
"""
    return _script(_bd_txn(head, body))


def build_add_sources(files: list[str], kind: str = "design", top: str = "") -> str:
    """Add HDL design or simulation files (used in place, not copied) and set the top."""
    kind = (kind or "design").strip().lower()
    fileset = {"design": "sources_1", "sim": "sim_1", "simulation": "sim_1"}.get(kind)
    if fileset is None:
        raise SocError("kind must be design or sim (constraints: add_constraints)")
    if not files and not top:
        raise SocError("give files and/or top")
    paths = [tcl_dir(f, "source file") for f in files or []]
    top = check(top, _INST, "top module") if top else ""
    body = "::vmcp::need_project\n"
    body += f"set fs [get_filesets {fileset}]\nset files {tcl_list(paths)}\nset top {tcl_word(top)}\n"
    body += r"""set have {}
foreach f [get_files -quiet -of $fs] { lappend have [file normalize $f] }
foreach f $files {
    if {![file isfile $f]} { error "VMCP: Source file not found: $f" }
    if {[lsearch -exact $have [file normalize $f]] >= 0} { ::vmcp::kv already_added $f; continue }
    add_files -norecurse -fileset $fs [list $f]  ;# a list: a path with spaces is ONE file
    ::vmcp::kv added $f
}
if {$top ne {}} {
    set_property top $top $fs
    if {[get_property NAME $fs] eq "sim_1"} { set_property top_lib xil_defaultlib $fs }
}
update_compile_order -fileset $fs
::vmcp::kv fileset [get_property NAME $fs]
::vmcp::kv top [get_property top $fs]
set n 0
foreach f [get_files -quiet -of $fs -filter {FILE_TYPE != "Block Designs"}] {
    if {[string match *.bd $f] || [string match */bd/* $f]} { continue }
    if {[incr n] > 40} { break }
    ::vmcp::kv source $f
}
"""
    return _script(body)


def build_run_dirs() -> str:
    """Run directories (for the report files) and their state."""
    body = r"""::vmcp::need_project
foreach r {impl_1 synth_1} {
    set ro [get_runs -quiet $r]
    if {$ro eq {}} { continue }
    ::vmcp::kv run_dir [get_property DIRECTORY $ro]
    ::vmcp::kv run "$r|[get_property STATUS $ro]|[get_property PROGRESS $ro]"
}
"""
    return _script(body)


def _pin_list(pins, what: str) -> list[str]:
    return [check(p, _PIN, what) for p in (pins or [])]


def build_add_ip(
    ip: str,
    instance: str = "",
    config: dict[str, object] | None = None,
    board_interfaces: dict[str, str] | None = None,
    connect_axi: bool = True,
    external: list[str] | None = None,
    external_names: dict[str, str] | None = None,
    ip_repo: str = "",
    design: str = "",
) -> str:
    ip = check(ip, _SIMPLE, "ip")
    instance = check(instance, _INST, "instance name") if instance else ""
    design = check(design, _INST, "design") if design else ""
    body = ""
    if ip_repo:
        body += _repo_snippet(tcl_dir(ip_repo, "ip_repo"))
    head = body + (f"::vmcp::bd {tcl_word(design)}\n" if design else "::vmcp::bd\n")
    body = f"set vlnv [::vmcp::ipdef {tcl_word(ip)}]\n"
    if instance:
        body += f"set inst {tcl_word(instance)}\n"
    else:
        body += r"""set base [lindex [split $vlnv :] 2]
set n 0
while {[get_bd_cells -quiet ${base}_$n] ne {}} { incr n }
set inst ${base}_$n
"""
    body += r"""if {[get_bd_cells -quiet $inst] ne {}} { error "VMCP: Cell '$inst' already exists." }
set c [create_bd_cell -type ip -vlnv $vlnv $inst]
set props [list_property $c]
"""
    pairs = []
    for k, v in (config or {}).items():
        key = k.strip()
        key = key if key.upper().startswith("CONFIG.") else "CONFIG." + key
        pairs.append(f"{tcl_word(check(key, _SIMPLE, 'config key'))} {tcl_word(v)}")
    if pairs:
        body += f"::vmcp::set_config $c [list {' '.join(pairs)}]\n"
    for pin, bif in (board_interfaces or {}).items():
        pin = check(pin, _INST, "board_interfaces pin")
        bif = check(bif, _SIMPLE, "board interface")
        body += (
            f"set pin {tcl_word(pin)}\nset bif {tcl_word(bif)}\n"
            + r"""
if {[lsearch -exact $props CONFIG.USE_BOARD_FLOW] >= 0} { set_property CONFIG.USE_BOARD_FLOW true $c }
set key CONFIG.[string toupper $pin]_BOARD_INTERFACE
if {[lsearch -exact $props $key] >= 0} { set_property $key $bif $c }
set ip_pin [get_bd_intf_pins -quiet $inst/$pin]
if {$ip_pin eq {}} {
    error "VMCP: '$inst' has no interface pin '$pin'. Interface pins: [get_bd_intf_pins -of $c]"
}
if {[lsearch -exact [get_board_part_interfaces -quiet] $bif] < 0} {
    error "VMCP: Board interface '$bif' does not exist. Board interfaces: [get_board_part_interfaces -quiet]"
}
apply_bd_automation -rule xilinx.com:bd_rule:board -config [list Board_Interface $bif] $ip_pin
"""
        )
    if connect_axi:
        body += r"""set ps [::vmcp::ps]
set slaves [get_bd_intf_pins -quiet -of $c -filter {MODE == Slave && VLNV =~ "*:aximm_rtl:*"}]
if {$slaves ne {} && [get_property CONFIG.PCW_USE_M_AXI_GP0 $ps] ne 1} {
    # build_hardware turns an unused GP0 off; an AXI peripheral needs it again.
    set_property CONFIG.PCW_USE_M_AXI_GP0 1 $ps
    ::vmcp::kv note "Enabled the PS port M_AXI_GP0 for the AXI connection."
}
foreach p $slaves {
    if {[get_bd_intf_nets -quiet -of $p] ne {}} { continue }
    apply_bd_automation -rule xilinx.com:bd_rule:axi4 -config [list Clk_master Auto Clk_slave Auto\
 Clk_xbar Auto Master $ps/M_AXI_GP0 Slave $p ddr_seg Auto intc_ip Auto master_apm 0] $p
}
"""
    body += _external_snippet("$inst", external, external_names)
    body += r"""assign_bd_address -quiet
save_bd_design
::vmcp::kv cell $inst
::vmcp::kv vlnv $vlnv
::vmcp::kv pins [::vmcp::cell_summary $c]
::vmcp::addr_lines
"""
    return _script(_bd_txn(head, body))


def _repo_snippet(repo: str) -> str:
    return (
        f"set repo {tcl_word(repo)}\n"
        + r"""::vmcp::need_project
if {![file isdirectory $repo]} { error "VMCP: IP repository folder not found: $repo" }
set paths [get_property ip_repo_paths [current_project]]
if {[lsearch -exact $paths $repo] < 0} {
    set_property ip_repo_paths [concat $paths [list $repo]] [current_project]
}
update_ip_catalog -rebuild
"""
    )


def _external_snippet(cell: str, pins, names) -> str:
    """make_bd_(intf_)pins_external for pins of `cell` (Tcl expr) with optional port names."""
    out = ""
    names = dict(names or {})
    for pin in _pin_list(pins, "external pin"):
        port = check(names.get(pin, ""), _INST, "external port name") if names.get(pin) else ""
        out += f"set pn {tcl_word(pin)}\nset port {tcl_word(port)}\n"
        out += f"set full {cell}/$pn\n" if cell else "set full $pn\n"
        out += r"""set ip [get_bd_intf_pins -quiet $full]
if {$ip ne {}} {
    set before [get_bd_intf_ports -quiet]
    make_bd_intf_pins_external $ip
    set new [::vmcp::added [get_bd_intf_ports -quiet] $before]
} else {
    set p [get_bd_pins -quiet $full]
    if {$p eq {}} { error "VMCP: No pin '$full' in the block design." }
    set before [get_bd_ports -quiet]
    make_bd_pins_external $p
    set new [::vmcp::added [get_bd_ports -quiet] $before]
}
if {$new eq {}} { error "VMCP: '$full' was not made external (already connected?)." }
if {$port eq {}} {
    # Vivado appends _0 (SPI_0 -> SPI_0_0); keep the pin's own name when it is free.
    set want [file tail $pn]
    if {[file tail $new] ne $want && [get_bd_ports -quiet /$want] eq {} && [get_bd_intf_ports -quiet /$want] eq {}} {
        set port $want
    }
}
if {$port ne {} && [file tail $new] ne $port} { set_property NAME $port $new; set new /$port }
::vmcp::kv external "$full -> $new"
"""
    return out


def build_connect(
    connections: list[list[str]] | None = None,
    external: list[str] | None = None,
    external_names: dict[str, str] | None = None,
    design: str = "",
) -> str:
    design = check(design, _INST, "design") if design else ""
    head = f"::vmcp::bd {tcl_word(design)}\n" if design else "::vmcp::bd\n"
    body = ""
    for pair in connections or []:
        if len(pair) != 2:
            raise SocError(f"each connection is [from, to]; got {pair}")
        a, b = (check(x.strip("/"), _PIN, "pin") for x in pair)
        body += (
            f"set a {tcl_word(a)}\nset b {tcl_word(b)}\n"
            + r"""
set ia [get_bd_intf_pins -quiet /$a]; if {$ia eq {}} { set ia [get_bd_intf_ports -quiet /$a] }
set ib [get_bd_intf_pins -quiet /$b]; if {$ib eq {}} { set ib [get_bd_intf_ports -quiet /$b] }
if {$ia ne {} && $ib ne {}} {
    connect_bd_intf_net $ia $ib
} else {
    set pa [get_bd_pins -quiet /$a]; if {$pa eq {}} { set pa [get_bd_ports -quiet /$a] }
    set pb [get_bd_pins -quiet /$b]; if {$pb eq {}} { set pb [get_bd_ports -quiet /$b] }
    if {$pa eq {}} { error "VMCP: No pin or port '$a' (form: cell/pin or port)." }
    if {$pb eq {}} { error "VMCP: No pin or port '$b' (form: cell/pin or port)." }
    set net [get_bd_nets -quiet -of $pa]
    if {$net ne {}} { connect_bd_net -net $net $pb } else { connect_bd_net $pa $pb }
}
::vmcp::kv connected "$a -> $b"
"""
        )
    body += _external_snippet("", external, external_names)
    body += "assign_bd_address -quiet\nsave_bd_design\n"
    return _script(_bd_txn(head, body))


def build_package_ip(
    ip_dir: str,
    name: str,
    top: str,
    vendor: str,
    library: str,
    version: str,
    description: str,
    repo: str,
    add_to_project: bool,
) -> str:
    ip_dir = tcl_dir(ip_dir, "ip_dir")
    repo = tcl_dir(repo, "ip_repo")
    body = (
        f"set ipdir {tcl_word(ip_dir)}\nset name {tcl_word(name)}\nset top {tcl_word(top)}\n"
        f"set vendor {tcl_word(vendor)}\nset lib {tcl_word(library)}\n"
        f"set ver {tcl_word(version)}\nset desc {tcl_word(description)}\n"
    )
    body += r"""
set main {}
catch {set main [current_project]}
set part xc7z020clg484-1
if {$main ne {}} { set part [get_property PART $main] }
set tmp [file join [file dirname $ipdir] _pkg_$name]
file delete -force $tmp
create_project -force pkg_$name $tmp -part $part
if {[catch {
    add_files -norecurse [glob -directory [file join $ipdir hdl] *]
    set_property top $top [current_fileset]
    update_compile_order -fileset sources_1
    ipx::package_project -root_dir $ipdir -vendor $vendor -library $lib -taxonomy /UserIP -set_current true
    set core [ipx::current_core]
    set_property name $name $core
    set_property display_name $name $core
    set_property version $ver $core
    set_property description $desc $core
    set_property core_revision [clock seconds] $core
    # Match the Vivado wizard: interface S00_AXI (software symbols ..._S00_AXI_BASEADDR).
    set bi [ipx::get_bus_interfaces -quiet s00_axi -of $core]
    if {$bi eq {}} { error "VMCP: The packager did not find the s00_axi AXI interface." }
    set_property NAME S00_AXI $bi
    set mm [ipx::get_memory_maps -quiet s00_axi -of $core]
    if {$mm ne {}} { set_property NAME S00_AXI $mm }
    set_property SLAVE_MEMORY_MAP_REF S00_AXI [ipx::get_bus_interfaces S00_AXI -of $core]
    set clk [ipx::get_bus_interfaces -quiet s00_axi_aclk -of $core]
    if {$clk ne {}} {
        set_property VALUE S00_AXI [ipx::get_bus_parameters ASSOCIATED_BUSIF -of $clk]
    }
    ipx::create_xgui_files $core
    ipx::update_checksums $core
    if {![ipx::check_integrity $core]} { error "VMCP: IP integrity check failed (see console)." }
    ipx::save_core $core
    set vlnv "$vendor:$lib:$name:$ver"
} err opts]} {
    catch {close_project}
    if {$main ne {}} { catch {current_project $main} }
    file delete -force $tmp
    return -options $opts $err
}
close_project
if {$main ne {}} { current_project $main }
file delete -force $tmp
::vmcp::kv vlnv $vlnv
::vmcp::kv ip_dir $ipdir
"""
    if add_to_project:
        body += (
            r"""if {$main ne {}} {
"""
            + _repo_snippet(repo).replace("\n", "\n    ")
            + r"""
    ::vmcp::kv in_catalog [expr {[get_ipdefs -all -quiet $vlnv] ne {}}]
    # Cells of an older revision of this IP need an upgrade before the next build.
    foreach d [get_bd_designs -quiet] {
        set old [get_bd_cells -quiet -hierarchical -filter "VLNV == $vlnv"]
        if {$old ne {}} {
            catch {upgrade_bd_cells $old}
            ::vmcp::kv upgraded_cells $old
        }
    }
}
"""
        )
    return _script(body)


def build_add_constraints(files: list[str], replace_existing: bool = False) -> str:
    paths = [tcl_dir(f, "constraint file") for f in files]
    body = "::vmcp::need_project\n"
    body += f"set files {tcl_list(paths)}\n"
    body += r"""foreach f $files {
    if {![file isfile $f]} { error "VMCP: Constraint file not found: $f" }
}
"""
    if replace_existing:
        body += r"""set old [get_files -quiet -of [get_filesets constrs_1] -filter {FILE_TYPE == XDC}]
if {$old ne {}} {
    remove_files -fileset constrs_1 $old
    ::vmcp::kv removed $old
}
"""
    body += r"""set imported [import_files -fileset constrs_1 -force -norecurse $files]
::vmcp::kv added $imported
::vmcp::kv constraints [get_files -quiet -of [get_filesets constrs_1] -filter {FILE_TYPE == XDC}]
set d {}
if {[get_files -quiet *.bd] ne {}} { catch {set d [::vmcp::bd]} }
if {$d ne {}} {
    # Port widths (GPIO width ...) are only propagated by validation: without it a 4-bit
    # port looks 1 bit wide and correct constraints are reported as missing.
    if {[catch {validate_bd_design -quiet}]} {
        ::vmcp::kv note "The block design does not validate yet, so port widths may be wrong;\
 build_hardware validates and checks the pins again."
    }
    foreach m [::vmcp::pin_check] { ::vmcp::kv unconstrained $m }
} elseif {[get_property top [current_fileset]] ne {}} {
    # HDL-only project: the ports of the top module (elaborated).
    if {[catch {set m [::vmcp::pin_check 1]} err]} {
        ::vmcp::kv note "Pins not checked: [string map {VMCP: {}} $err]"
    } else {
        foreach x $m { ::vmcp::kv unconstrained $x }
    }
}
"""
    return _script(body)


def build_design_info(design: str = "", cell: str = "", config_filter: str = "") -> str:
    return _script(_design_info_body(design, cell, config_filter))


def _design_info_body(design: str = "", cell: str = "", config_filter: str = "") -> str:
    design = check(design, _INST, "design") if design else ""
    cell = check(cell.strip("/"), _PIN, "cell") if cell else ""
    config_filter = check(config_filter, _SIMPLE, "config_filter") if config_filter else "*"
    body = r"""set p [::vmcp::need_project]
::vmcp::kv project [get_property DIRECTORY $p]/$p.xpr
::vmcp::kv part [get_property PART $p]
::vmcp::kv board_part [get_property board_part $p]
if {[get_property board_part $p] ne {}} {
    ::vmcp::board_repo
    ::vmcp::kv board_interfaces [get_board_part_interfaces -quiet]
}
::vmcp::kv ip_repos [get_property ip_repo_paths $p]
::vmcp::kv top [get_property top [current_fileset]]
::vmcp::kv constraints [get_files -quiet -of [get_filesets constrs_1] -filter {FILE_TYPE == XDC}]
::vmcp::kv block_designs [get_files -quiet *.bd]
"""
    body += (
        f"set d [::vmcp::bd {tcl_word(design)}]\n"
        if design
        else "set d {}\nif {[get_files -quiet *.bd] ne {}} { catch {set d [::vmcp::bd]} }\n"
    )
    body += r"""if {$d ne {}} {
    ::vmcp::kv design $d
    foreach c [lsort [get_bd_cells -quiet]] {
        ::vmcp::kv cell "[file tail $c]|[get_property VLNV $c]|[::vmcp::cell_summary $c]"
    }
    foreach x [lsort [get_bd_intf_ports -quiet]] {
        ::vmcp::kv port "[file tail $x]|interface|[get_property MODE $x]"
    }
    foreach x [lsort [get_bd_ports -quiet]] {
        # DDR_* / FIXED_IO_* are the PS interface ports, already listed as interfaces.
        if {[string match DDR_* [file tail $x]] || [string match FIXED_IO_* [file tail $x]]} { continue }
        set w [expr {[get_property LEFT $x] eq {} ? 1 : abs([get_property LEFT $x]-[get_property RIGHT $x])+1}]
        if {[get_property LEFT $x] eq {}} {
            # Port widths are only propagated by validation; take the connected pin's width.
            foreach q [get_bd_pins -quiet -of [get_bd_nets -quiet -of $x]] {
                if {[get_property LEFT $q] ne {}} {
                    set w [expr {abs([get_property LEFT $q]-[get_property RIGHT $q])+1}]
                    break
                }
            }
        }
        ::vmcp::kv port "[file tail $x]|[get_property DIR $x]|$w"
    }
    catch {::vmcp::addr_lines}
    if {[catch {set m [::vmcp::pin_check]}] == 0} {
        foreach x $m { ::vmcp::kv unconstrained $x }
    }
}
foreach r {synth_1 impl_1} {
    set ro [get_runs -quiet $r]
    if {$ro ne {}} { ::vmcp::kv run "$r|[get_property STATUS $ro]|[get_property PROGRESS $ro]|[get_property NEEDS_REFRESH $ro]" }
}
foreach x [glob -nocomplain -directory [get_property DIRECTORY $p] *.xsa] { ::vmcp::kv xsa $x }
"""
    if cell:
        body += f"set cell {tcl_word(cell)}\nset flt {tcl_word(config_filter)}\n"
        body += r"""set c [get_bd_cells -quiet /$cell]
if {$c eq {}} { error "VMCP: No cell '$cell' in the block design (see the cells list of get_design_info)." }
set n 0
foreach k [lsort [list_property $c CONFIG.*]] {
    if {![string match -nocase CONFIG.$flt $k]} { continue }
    if {[incr n] > 400} { ::vmcp::kv warning "More than 400 CONFIG values: narrow config_filter (e.g. *GPIO*)."; break }
    ::vmcp::kv ip_config "[string range $k 7 end]=[get_property $k $c]"
}
"""
    return body


_HDL_PIN_CHECK = r"""set missing [::vmcp::pin_check 1]
    if {$missing ne {}} {
        error "VMCP: Not started: top-level ports without PACKAGE_PIN/IOSTANDARD in the .xdc\
 files: [join $missing {, }] (add_constraints shows every port's status). If the constraints\
 are there in a form this check\
 cannot read, call build_hardware(check_pins=false)."
    }"""


def build_launch_build(
    design: str = "", jobs: int = 4, check_pins: bool = True, top: str = ""
) -> str:
    design = check(design, _INST, "design") if design else ""
    top = check(top, _INST, "top module") if top else ""
    jobs = max(1, min(int(jobs), 32))
    body = ""
    if not design:
        # HDL flow: an HDL top of your own (no block design, or top= given explicitly).
        body += f"::vmcp::need_project\nset top {tcl_word(top)}\n"
        body += r"""if {$top ne {} || [get_files -quiet *.bd] eq {}} {
    if {$top ne {}} { set_property top $top [current_fileset] }
    update_compile_order -fileset sources_1
    set t [get_property top [current_fileset]]
    if {$t eq {}} {
        error "VMCP: No top module. Add your HDL with add_sources(files=\[...\], top=<module>)."
    }
    if {[get_files -quiet -of [get_filesets constrs_1] -filter {FILE_TYPE == XDC}] eq {}} {
        error "VMCP: No constraint (.xdc) files: every top-level port needs PACKAGE_PIN and\
 IOSTANDARD, and a clock input needs create_clock (add_constraints)."
    }
    ::vmcp::kv flow hdl
    HDL_PIN_CHECK
    reset_run synth_1
    launch_runs impl_1 -to_step write_bitstream -jobs JOBS
    ::vmcp::kv launched impl_1
    ::vmcp::kv top $t
    return [join $::vmcp::r \n]
}
""".replace("JOBS", str(jobs)).replace("HDL_PIN_CHECK", _HDL_PIN_CHECK if check_pins else "")
    body += f"set d [::vmcp::bd {tcl_word(design)}]\n" if design else "set d [::vmcp::bd]\n"
    body += r"""assign_bd_address -quiet
if {![catch {::vmcp::ps} ps]} {
    # An enabled PS master port with nothing on it fails validation (its ACLK has no clock).
    foreach gp {M_AXI_GP0 M_AXI_GP1} {
        set key CONFIG.PCW_USE_$gp
        if {[lsearch -exact [list_property $ps] $key] < 0 || [get_property $key $ps] ne 1} { continue }
        set pin [get_bd_intf_pins -quiet $ps/$gp]
        if {$pin ne {} && [get_bd_intf_nets -quiet -of $pin] eq {}} {
            set_property $key 0 $ps
            ::vmcp::kv note "Disabled the unused PS port $gp (nothing connected to it; its clock\
 input would fail validation). add_ip_to_design enables it again when needed."
        }
    }
}
validate_bd_design
save_bd_design
set name [get_property NAME $d]
set bdf [get_files $name.bd]
set wrapper_name ${name}_wrapper
set have [get_files -quiet -of [get_filesets sources_1] */${wrapper_name}.v]
if {$have eq {}} { set have [get_files -quiet -of [get_filesets sources_1] */${wrapper_name}.vhd] }
if {$have eq {}} {
    add_files -norecurse [make_wrapper -files $bdf -top]
    ::vmcp::kv wrapper created
}
set_property top $wrapper_name [current_fileset]
update_compile_order -fileset sources_1
if {[get_files -quiet -of [get_filesets constrs_1] -filter {FILE_TYPE == XDC}] eq {}} {
    ::vmcp::kv warning "No constraint (.xdc) files. Pins made external by hand need LOC/IOSTANDARD\
 constraints (add_constraints) or write_bitstream fails (only board-automation ports are covered)."
}
"""
    if check_pins:
        body += r"""set missing [::vmcp::pin_check]
if {$missing ne {}} {
    error "VMCP: Not started: top-level ports without PACKAGE_PIN/IOSTANDARD in the .xdc files:\
 [join $missing {, }]. Every port of the wrapper needs both, also unused pins of an interface\
 (e.g. SPI io1/ss): put those on a free pin of a 3.3 V bank (a Pmod pin) with LVCMOS33.\
 get_design_info lists the exact names (top_level_ports). If the constraints are there in a\
 form this check cannot read, call build_hardware(check_pins=false)."
}
"""
    body += "reset_run synth_1\n"
    body += f"launch_runs impl_1 -to_step write_bitstream -jobs {jobs}\n"
    body += r"""::vmcp::kv launched impl_1
::vmcp::kv top $wrapper_name
"""
    return _script(body)


def build_build_status(export_xsa: bool = True, xsa_path: str = "") -> str:
    xsa = tcl_dir(xsa_path, "xsa_path") if xsa_path else ""
    body = r"""set p [::vmcp::need_project]
set state done
foreach r {synth_1 impl_1} {
    set ro [get_runs -quiet $r]
    if {$ro eq {}} { error "VMCP: Run $r does not exist. Start the build with build_hardware." }
    set st [get_property STATUS $ro]
    ::vmcp::kv run "$r|$st|[get_property PROGRESS $ro]"
    set log [file join [get_property DIRECTORY $ro] runme.log]
    if {[string match -nocase *error* $st] || [string match -nocase *failed* $st]} {
        set state failed
        if {[file isfile $log]} {
            set f [open $log]; set lines [split [read $f] \n]; close $f
            set n 0
            foreach l $lines {
                if {[string match "ERROR:*" $l] || [string match "CRITICAL WARNING:*" $l]} {
                    ::vmcp::kv log_error $l
                    if {[incr n] >= 15} { break }
                }
            }
        }
        ::vmcp::kv log $log
        if {[get_files -quiet *.bd] ne {} && [catch {::vmcp::bd}] == 0 && [catch {set m [::vmcp::pin_check]}] == 0} {
            foreach x $m { ::vmcp::kv unconstrained $x }
        }
    } elseif {![string match "*Complete!*" $st] && $state ne "failed"} {
        set state running
    }
}
set impl [get_runs impl_1]
if {$state eq "done" && ![string match "*write_bitstream Complete*" [get_property STATUS $impl]]} {
    set state running
}
::vmcp::kv state $state
if {$state eq "done"} {
    ::vmcp::kv wns [get_property STATS.WNS $impl]
    ::vmcp::kv whs [get_property STATS.WHS $impl]
    if {[get_property STATS.WNS $impl] ne {} && [get_property STATS.WNS $impl] < 0} {
        ::vmcp::kv warning "Timing not met (WNS < 0): the design may misbehave on the board."
    }
    set bit [lindex [glob -nocomplain -directory [get_property DIRECTORY $impl] *.bit] 0]
    ::vmcp::kv bitstream $bit
    ::vmcp::kv needs_refresh [get_property NEEDS_REFRESH $impl]
    set nw 0
    set nc 0
    foreach r {synth_1 impl_1} {
        set log [file join [get_property DIRECTORY [get_runs $r]] runme.log]
        if {![file isfile $log]} { continue }
        set f [open $log]; set lines [split [read $f] \n]; close $f
        foreach l $lines {
            if {[string match "CRITICAL WARNING:*" $l]} {
                if {[incr nc] <= 10} { ::vmcp::kv run_critical [string range $l 0 300] }
            } elseif {[string match "WARNING:*" $l]} {
                incr nw
            }
        }
    }
    ::vmcp::kv run_warning_count $nw
    ::vmcp::kv run_critical_count $nc
    if {[get_files -quiet *.bd] eq {}} {
        ::vmcp::kv note "No block design, so no .xsa (that is for ARM software). Load the\
 bitstream with program_device(bitstream=...)."
    }
"""
    if export_xsa:
        body += "    if {[get_files -quiet *.bd] ne {}} {\n"
        body += (
            f"    set xsa {tcl_word(xsa)}\n"
            if xsa
            else "    set xsa [file join [get_property DIRECTORY $p] [get_property top [current_fileset]].xsa]\n"
        )
        body += r"""    write_hw_platform -fixed -include_bit -force -file $xsa
    ::vmcp::kv exported_xsa $xsa
    }
"""
    body += "}\n"
    return _script(body)


# --------------------------------------------------------------------------- results


_LISTS = {
    "address": "address_map", "cell": "cells", "port": "ports", "external": "externals",
    "connected": "connections", "warning": "warnings", "run": "runs", "log_error": "log_errors",
    "xsa": "xsa_files", "upgraded_cells": "upgraded_cells", "top_port": "top_level_ports",
    "unconstrained": "unconstrained_ports", "ip_config": "ip_config",
    "run_critical": "run_critical_warnings", "changed": "changed", "removed": "removed",
    "added": "added", "already_added": "already_added", "source": "sources",
    "run_dir": "run_dirs",
}  # fmt: skip


def parse_kv(text: str) -> dict[str, object]:
    """key=value lines -> dict; repeated keys (cell, port, address, ...) become lists."""
    out: dict[str, object] = {}
    for line in (text or "").splitlines():
        key, sep, value = line.partition("=")
        if not sep:
            continue
        key = key.strip()
        if key in _LISTS:
            out.setdefault(_LISTS[key], []).append(value)  # type: ignore[union-attr]
        else:
            out[key] = value
    if "address_map" in out:
        out["address_map"] = [
            dict(zip(("segment", "offset", "range", "slave"), a.split("|"), strict=False))
            for a in out["address_map"]  # type: ignore[union-attr]
        ]
    for key in ("ps_peripherals", "board_interfaces"):
        if isinstance(out.get(key), str):
            out[key] = str(out[key]).split()
    return out


_MSG = re.compile(r"^(ERROR|CRITICAL WARNING|WARNING):")
_NOISE = ("[Board 49-26]", "[IP_Flow 19-11888]", "[IP_Flow 19-11770]", "[IP_Flow 19-2187]",
          "[IP_Flow 19-4994]")  # fmt: skip


_NOT_CONTINUATION = ("INFO:", "Vivado%", "@@VSS", "#", "Resolution:")


def summarize_console(console: str, keep_warnings: int = 10) -> dict[str, object]:
    """Errors and critical warnings in full, plain warnings capped; INFO dropped."""
    errors, critical, warnings = [], [], []
    target: list[str] | None = None  # message whose text continues on the next lines
    for line in (console or "").splitlines():
        text = line.strip()
        m = _MSG.match(text)
        if not m:
            # e.g. [BD 41-758] "...not connected to a valid clock source:" lists the pins below.
            if target is not None and text and not text.startswith(_NOT_CONTINUATION):
                if len(target[-1]) < 1200:
                    target[-1] += " " + text[:300]
                continue
            target = None
            continue
        kind = m.group(1)
        dest = errors if kind == "ERROR" else critical if kind.startswith("CRITICAL") else warnings
        dest.append(text[:400])
        target = dest if text.endswith(":") and dest is not warnings else None
    out: dict[str, object] = {}
    if errors:
        out["errors"] = errors[:30]
    if critical:
        out["critical_warnings"] = critical[:30]
    if warnings:
        # Board-store scan and IP-packager boilerplate are useless to the agent.
        useful = [w for w in warnings if not any(n in w for n in _NOISE)]
        if len(useful) < len(warnings):
            out["ignored_warnings"] = len(warnings) - len(useful)  # known-harmless (board scan ...)
        if useful:
            out["warning_count"] = len(useful)
            out["warnings"] = list(dict.fromkeys(useful))[:keep_warnings]
    return out
