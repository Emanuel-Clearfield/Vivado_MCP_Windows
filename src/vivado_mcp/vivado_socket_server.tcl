################################################################################
# vivado_socket_server.tcl
#
# Startup script for the Vivado-hosted Tcl socket server.
#
# Launch Vivado with (the Python launcher does this for you):
#   vivado.bat -mode tcl -source vivado_socket_server.tcl -nojournal -log <file>
#
# Environment (all optional except where noted)
#   VIVADO_TCL_SERVER_HOST     bind address            (default 127.0.0.1)
#   VIVADO_TCL_SERVER_PORT     bind port               (default 9877)
#   VIVADO_TCL_SERVER_TOKEN    shared secret. When set, EVERY request must carry
#                              the same value in its "token" field, otherwise it
#                              is rejected and the connection is closed.
#   VIVADO_TCL_SERVER_VERBOSE  1 = print client connect/disconnect lines
#   VIVADO_TCL_SERVER_GUI      1 = GUI mode (automatic when Vivado runs as the GUI)
#
# GUI mode: offer an already open Vivado GUI to the agent
# --------------------------------------------------------
# In the GUI's Tcl Console:   source -notrace <this file>
# The server then lives in the GUI's own event loop (no vwait, the GUI stays usable),
# picks a free port and a random token itself, and writes
# ~/.vivado_mcp/logs/gui_session.json (host, port, token, pid, console_log = the GUI's
# vivado.log), where the MCP's start_session finds it. An "exit" request (stop_session)
# only closes the server: the GUI keeps running. `vss_shutdown` does the same by hand;
# sourcing the file again restarts the server. While an agent command runs, the GUI is
# frozen (one Tcl thread): clicks made meanwhile are replayed afterwards and may fail.
#
# Ready signal
# ------------
# After the socket is bound ONE JSON line is written to stdout:
#   {"status": "ready", "host": "127.0.0.1", "port": 9877, "pid": 1234}
# or on failure:
#   {"status": "error", "message": "<reason>"}
#
# Wire protocol (line-delimited JSON, one JSON object per line)
# -------------------------------------------------------------
# Requests
#   {"op": "exec", "id": "<opaque>", "command": "<tcl>", "token": "<secret>"}
#   {"op": "ping", "token": "<secret>"}
#   {"op": "exit", "token": "<secret>"}
#   ("op" defaults to "exec" when a "command" field is present.)
#
# Responses (one line)
#   {"status": "ok",    "id": "..", "result": "<tcl result>", "error": null, "code": 0}
#   {"status": "error", "id": "..", "result": "",             "error": "<msg>", "code": 1}
#   {"status": "ok", "pong": true, "pid": 1234, "version": "2025.2"}   (ping)
#
# Console capture
# ---------------
# Vivado's own INFO/WARNING/ERROR messages are written below Tcl's channels, so
# they cannot be captured from inside Tcl (and `redirect` does not exist in
# 2025.2). Instead every exec prints two marker lines around the command:
#   @@VSS-BEGIN <id>@@   ...command output / Vivado messages...   @@VSS-END <id>@@
# The Python client launches Vivado with -log and slices the log file between
# the markers. The END marker doubles as a "log is flushed up to here" signal.
#
# Security
# --------
# Binds to loopback by default. Vivado Tcl has full filesystem / process access:
# never expose this port. The token defeats cross-protocol attacks (e.g. a web
# page POSTing a JSON body to 127.0.0.1:<port>); lines that are not a JSON
# object are dropped without a reply.
################################################################################

package require Tcl 8.5

proc vss_env {name default} {
    if {[info exists ::env($name)]} { return $::env($name) }
    return $default
}

# GUI mode. The MCP launcher always sets VIVADO_TCL_SERVER_GUI=0. Sourced by hand, it is
# GUI mode unless Vivado says it runs in tcl/batch mode: a vwait in the GUI would freeze it.
if {[info exists ::env(VIVADO_TCL_SERVER_GUI)]} {
    set ::vss_gui [expr {$::env(VIVADO_TCL_SERVER_GUI) ? 1 : 0}]
} elseif {![catch {set ::rdi::mode} _vss_mode] && $_vss_mode in {tcl batch}} {
    set ::vss_gui 0
} else {
    set ::vss_gui 1
}

# Sourced again (GUI mode): close the previous server first.
if {[info exists ::vss_server_sock]} {
    foreach _vss_c $::vss_clients { catch {close $_vss_c} }
    catch {close $::vss_server_sock}
    unset ::vss_server_sock
}

proc vss_make_token {} {
    # Nobody passes us a token in GUI mode. Tcl has no crypto RNG, so mix several
    # varying sources; the token only has to defeat blind cross-protocol requests.
    set seed [expr {([clock microseconds] ^ ([pid] << 16) ^ [clock clicks] ^ [info cmdcount]) & 0x7fffffff}]
    expr {srand($seed)}
    set t ""
    for {set i 0} {$i < 32} {incr i} { append t [format %x [expr {int(rand() * 16)}]] }
    return $t
}

set ::vss_host    [vss_env VIVADO_TCL_SERVER_HOST 127.0.0.1]
set ::vss_port    [vss_env VIVADO_TCL_SERVER_PORT 9877]
set ::vss_token   [vss_env VIVADO_TCL_SERVER_TOKEN ""]
set ::vss_verbose [vss_env VIVADO_TCL_SERVER_VERBOSE 0]
if {$::vss_gui} {
    # Never reuse inherited port/token variables (they may be the MCP's own Vivado's or
    # left over in this interpreter): always a free port and a fresh token.
    set ::vss_host 127.0.0.1
    set ::vss_port 0
    set ::vss_token [vss_make_token]
}

# Line buffering keeps our own output in order with Vivado's message stream.
catch {fconfigure stdout -buffering line}
catch {fconfigure stderr -buffering line}

# Track connected client channels so we can clean them up on exit.
set ::vss_clients {}

# -- JSON: encoding ------------------------------------------------------------

proc vss_json_escape {str} {
    set str [string map [list \
        "\\" "\\\\" "\"" "\\\"" "\n" "\\n" "\r" "\\r" "\t" "\\t" \
        "\b" "\\b" "\f" "\\f" "\u0000" "\\u0000"] $str]
    # Remaining control characters (ESC, etc.) must be \u00XX escaped or the
    # reply is invalid JSON.
    if {[regexp {[\u0001-\u001f]} $str]} {
        set out ""
        foreach ch [split $str ""] {
            scan $ch %c cp
            if {$cp < 32} {
                append out [format "\\u%04x" $cp]
            } else {
                append out $ch
            }
        }
        set str $out
    }
    return $str
}

proc vss_ok_json {id result code} {
    return "{\"status\": \"ok\", \"id\": \"[vss_json_escape $id]\", \"result\": \"[vss_json_escape $result]\", \"error\": null, \"code\": $code}"
}

proc vss_err_json {id msg code {result ""}} {
    return "{\"status\": \"error\", \"id\": \"[vss_json_escape $id]\", \"result\": \"[vss_json_escape $result]\", \"error\": \"[vss_json_escape $msg]\", \"code\": $code}"
}

# -- JSON: decoding ------------------------------------------------------------

# Decode the BODY of a JSON string (no surrounding quotes).
proc vss_json_unescape {s} {
    if {[string first "\\" $s] < 0} { return $s }
    set out ""
    set i 0
    set n [string length $s]
    while {$i < $n} {
        set j [string first "\\" $s $i]
        if {$j < 0} { append out [string range $s $i end]; break }
        if {$j > $i} { append out [string range $s $i [expr {$j - 1}]] }
        set c [string index $s [expr {$j + 1}]]
        set i [expr {$j + 2}]
        switch -exact -- $c {
            n { append out "\n" }
            r { append out "\r" }
            t { append out "\t" }
            b { append out "\b" }
            f { append out "\f" }
            u {
                set hex [string range $s $i [expr {$i + 3}]]
                if {![regexp {^[0-9a-fA-F]{4}$} $hex]} { error "bad \\u escape" }
                scan $hex %x cp
                incr i 4
                # UTF-16 surrogate pair -> one code point
                if {$cp >= 0xD800 && $cp <= 0xDBFF && [string range $s $i [expr {$i + 1}]] eq "\\u"} {
                    set hex2 [string range $s [expr {$i + 2}] [expr {$i + 5}]]
                    if {[regexp {^[0-9a-fA-F]{4}$} $hex2]} {
                        scan $hex2 %x lo
                        if {$lo >= 0xDC00 && $lo <= 0xDFFF} {
                            set cp [expr {0x10000 + (($cp - 0xD800) << 10) + ($lo - 0xDC00)}]
                            incr i 6
                        }
                    }
                }
                append out [format %c $cp]
            }
            default { append out $c }
        }
    }
    return $out
}

# Parse a FLAT JSON object (string / number / true / false / null values) into
# a dict. Top-level keys only, so text inside the "command" string can never be
# mistaken for another field (e.g. a forged "token").
proc vss_json_parse {line} {
    if {![regexp -start 0 -indices {\A\s*\{\s*} $line m]} { error "not a JSON object" }
    set pos [expr {[lindex $m 1] + 1}]
    set result [dict create]
    if {[regexp -start $pos -indices {\A\}\s*\Z} $line m]} { return $result }
    while 1 {
        if {![regexp -start $pos -indices {\A"((?:[^"\\]|\\.)*)"\s*:\s*} $line m kr]} {
            error "expected a key at offset $pos"
        }
        set key [vss_json_unescape [string range $line [lindex $kr 0] [lindex $kr 1]]]
        set pos [expr {[lindex $m 1] + 1}]
        if {[regexp -start $pos -indices {\A"((?:[^"\\]|\\.)*)"} $line m vr]} {
            set val [vss_json_unescape [string range $line [lindex $vr 0] [lindex $vr 1]]]
        } elseif {[regexp -start $pos -indices {\A(-?[0-9][0-9eE+.\-]*|true|false|null)} $line m vr]} {
            set val [string range $line [lindex $vr 0] [lindex $vr 1]]
        } else {
            error "unsupported value for \"$key\""
        }
        dict set result $key $val
        set pos [expr {[lindex $m 1] + 1}]
        if {[regexp -start $pos -indices {\A\s*,\s*} $line m]} {
            set pos [expr {[lindex $m 1] + 1}]
            continue
        }
        if {[regexp -start $pos -indices {\A\s*\}\s*\Z} $line m]} { break }
        error "expected , or \} at offset $pos"
    }
    return $result
}

# -- Per-client handler --------------------------------------------------------

proc vss_send {chan json} {
    if {[catch {puts $chan $json; flush $chan}]} { return 0 }
    return 1
}

proc vss_client_readable {chan addr port} {
    if {[catch {gets $chan line} nbytes] || [eof $chan]} {
        vss_close_client $chan $addr $port
        return
    }
    if {$nbytes < 0} {
        # Non-blocking channel: -1 with fblocked means "line not complete yet"
        # (large commands arrive in several chunks). Wait for more data.
        if {[fblocked $chan]} { return }
        vss_close_client $chan $addr $port
        return
    }

    set line [string trim $line]
    if {$line eq ""} { return }

    # Not a JSON object (e.g. the request line / headers of an HTTP request):
    # not for us. Drop the connection without replying.
    if {[string index $line 0] ne "\{"} {
        vss_close_client $chan $addr $port
        return
    }

    if {[catch {vss_json_parse $line} req]} {
        vss_send $chan [vss_err_json "" "Malformed JSON request: $req" 1]
        return
    }

    # Authentication
    if {$::vss_token ne ""} {
        set tok [expr {[dict exists $req token] ? [dict get $req token] : ""}]
        if {$tok ne $::vss_token} {
            vss_send $chan [vss_err_json "" "unauthorized" 1]
            vss_close_client $chan $addr $port
            return
        }
    }

    set id [expr {[dict exists $req id] ? [dict get $req id] : ""}]
    if {[dict exists $req op]} {
        set op [dict get $req op]
    } elseif {[dict exists $req command]} {
        set op exec
    } else {
        set op ""
    }

    switch -exact -- $op {
        ping {
            set ver ""
            catch {set ver [version -short]}
            set gui [expr {$::vss_gui ? "true" : "false"}]
            vss_send $chan "{\"status\": \"ok\", \"pong\": true, \"pid\": [pid], \"version\": \"[vss_json_escape $ver]\", \"gui\": $gui}"
        }
        exit {
            set msg [expr {$::vss_gui ? "Agent server closed; the Vivado GUI keeps running." : "Vivado shutting down."}]
            vss_send $chan [vss_ok_json $id $msg 0]
            after 200
            vss_shutdown
        }
        exec {
            vss_exec $chan $addr $port $id [expr {[dict exists $req command] ? [dict get $req command] : ""}]
        }
        default {
            vss_send $chan [vss_err_json $id "Unknown or missing op/command in request." 1]
        }
    }
}

proc vss_exec {chan addr port id cmd} {
    if {$cmd eq ""} {
        vss_send $chan [vss_err_json $id "Empty command." 1]
        return
    }

    # Echo for people watching the Vivado window / log (outside the markers). Long scripts
    # (the design tools send ~250 lines) are shortened; the session log keeps the full text.
    set lines [split [string trim $cmd] "\n"]
    if {[llength $lines] > 5} {
        puts stdout "Vivado% [lindex $lines 0] ... ([llength $lines] lines)"
    } else {
        puts stdout "Vivado% $cmd"
    }
    puts stdout "@@VSS-BEGIN $id@@"
    flush stdout

    # Run in the global scope. rc: 0 ok, 1 error, 2 `return`, 3 break, 4 continue.
    set t0 [clock milliseconds]
    set rc [catch {uplevel #0 $cmd} result]

    flush stdout
    flush stderr
    puts stdout "@@VSS-END $id@@"
    set ms [expr {[clock milliseconds] - $t0}]
    if {$::vss_gui && $ms >= 2000} {
        # Tell the GUI user why Vivado did not respond.
        puts stdout "\[agent\] command took [format %.1f [expr {$ms / 1000.0}]] s (the GUI was busy meanwhile)"
    }
    flush stdout

    if {$rc == 0 || $rc == 2} {
        if {$result ne ""} { puts stdout $result; flush stdout }
        set response [vss_ok_json $id $result $rc]
    } else {
        if {$rc == 3} {
            set result "invoked \"break\" outside of a loop"
        } elseif {$rc == 4} {
            set result "invoked \"continue\" outside of a loop"
        }
        puts stderr "ERROR: $result"
        flush stderr
        set response [vss_err_json $id $result $rc]
    }

    if {![vss_send $chan $response]} {
        vss_close_client $chan $addr $port
    }
}

proc vss_close_client {chan addr port} {
    catch {close $chan}
    set idx [lsearch -exact $::vss_clients $chan]
    if {$idx >= 0} {
        set ::vss_clients [lreplace $::vss_clients $idx $idx]
    }
    if {$::vss_verbose} {
        puts stdout "VivadoTCLServer: client $addr:$port disconnected."
        flush stdout
    }
}

# -- Accept callback -----------------------------------------------------------

proc vss_accept {chan addr port} {
    if {$::vss_verbose} {
        puts stdout "VivadoTCLServer: client connected from $addr:$port"
        flush stdout
    }
    lappend ::vss_clients $chan
    fconfigure $chan \
        -buffering line \
        -translation auto \
        -encoding utf-8 \
        -blocking 0
    fileevent $chan readable [list vss_client_readable $chan $addr $port]
}

# -- Graceful shutdown ---------------------------------------------------------

proc vss_shutdown {} {
    foreach chan $::vss_clients { catch {close $chan} }
    set ::vss_clients {}
    catch {close $::vss_server_sock}
    catch {unset ::vss_server_sock}
    if {$::vss_gui} {
        # The GUI is the user's: only stop serving the agent.
        catch {file delete [vss_gui_state_path]}
        puts stdout "VivadoTCLServer: agent connection closed (the GUI keeps running)."
        flush stdout
        return
    }
    puts stdout "VivadoTCLServer: shutting down."
    flush stdout
    catch {exit}
}

# -- GUI mode: state file for the MCP ------------------------------------------

proc vss_gui_state_path {} {
    if {[info exists ::env(VIVADO_MCP_LOG_DIR)] && $::env(VIVADO_MCP_LOG_DIR) ne ""} {
        set dir $::env(VIVADO_MCP_LOG_DIR)
    } elseif {[info exists ::env(USERPROFILE)]} {
        set dir [file join $::env(USERPROFILE) .vivado_mcp logs]
    } else {
        set dir [file join $::env(HOME) .vivado_mcp logs]
    }
    return [file join $dir gui_session.json]
}

proc vss_gui_log_path {} {
    # The GUI writes vivado.log into its start directory; Vivado knows the name.
    if {[catch {file normalize [::rdi::get_log_filename]} path] || ![file isfile $path]} {
        return ""
    }
    return $path
}

proc vss_write_gui_state {port} {
    set path [vss_gui_state_path]
    set log [vss_gui_log_path]
    set fields [list \
        "\"host\": \"[vss_json_escape $::vss_host]\"" \
        "\"port\": $port" \
        "\"token\": \"[vss_json_escape $::vss_token]\"" \
        "\"pid\": [pid]" \
        "\"console_log\": \"[vss_json_escape $log]\"" \
        "\"gui\": true" \
        "\"started_at\": [clock seconds]"]
    file mkdir [file dirname $path]
    set f [open $path w]
    puts $f "\{[join $fields {, }]\}"
    close $f
    return $log
}

# -- Start the server and emit the ready signal --------------------------------

if {[catch {
    set ::vss_server_sock [socket -server vss_accept -myaddr $::vss_host $::vss_port]
} err]} {
    puts stdout "{\"status\": \"error\", \"message\": \"[vss_json_escape $err]\"}"
    flush stdout
} elseif {$::vss_gui} {
    set _vss_port [lindex [fconfigure $::vss_server_sock -sockname] 2]
    if {[catch {vss_write_gui_state $_vss_port} _vss_log]} {
        puts stdout "VivadoTCLServer: could not write [vss_gui_state_path]: $_vss_log"
    } else {
        puts stdout "VivadoTCLServer: this Vivado GUI is open to the agent (port $_vss_port)."
        puts stdout "  The agent connects with start_session. Stop with: vss_shutdown"
        if {$_vss_log eq ""} {
            puts stdout "  No log file found: the agent will not see Vivado's INFO/WARNING messages."
        }
    }
    flush stdout
} else {
    puts stdout "{\"status\": \"ready\", \"host\": \"$::vss_host\", \"port\": $::vss_port, \"pid\": [pid]}"
    flush stdout
}

# Batch/tcl mode: keep the Tcl event loop running so fileevent callbacks fire.
# GUI mode: the GUI's own event loop serves the socket (vwait would freeze it).
if {!$::vss_gui} {
    vwait ::_vss_never
}
