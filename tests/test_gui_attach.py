"""GUI mode: attach to the user's Vivado GUI (gui_session.json), never launch or kill it."""

from __future__ import annotations

import json
import socket
import threading
from pathlib import Path

import pytest

from vivado_mcp import server
from vivado_mcp.vivado_native_tcp_session import VivadoNativeTCPError, VivadoNativeTCPSession

TOKEN = "gui-token"


class FakeGui:
    """Speaks the server's JSON-lines protocol like the GUI-mode Tcl server."""

    def __init__(self, log: Path, busy: threading.Event | None = None):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        self.log = log
        self.busy = busy
        self.requests: list[dict] = []
        self.closed = False
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while not self.closed:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            with conn:
                line = conn.makefile("rb").readline()
                if not line:
                    continue
                req = json.loads(line)
                self.requests.append(req)
                if req.get("token") != TOKEN:
                    conn.sendall(b'{"status": "error", "error": "unauthorized"}\n')
                    continue
                if self.busy is not None and self.busy.is_set():
                    continue  # no reply: like a GUI stuck in a command
                op = req.get("op")
                if op == "ping":
                    resp = {"status": "ok", "pong": True, "pid": 4242, "version": "2025.2", "gui": True}
                elif op == "exit":
                    resp = {"status": "ok", "result": "Agent server closed", "error": None, "code": 0}
                    conn.sendall((json.dumps(resp) + "\n").encode())
                    self.close()
                    return
                else:
                    cid = req["id"]
                    with self.log.open("a", encoding="utf-8") as f:
                        f.write(f"Vivado% {req['command']}\n@@VSS-BEGIN {cid}@@\n")
                        f.write("INFO: [Test 1-1] from the gui\n")
                        f.write(f"@@VSS-END {cid}@@\n")
                    resp = {"status": "ok", "id": cid, "result": "gui:" + req["command"], "error": None, "code": 0}
                conn.sendall((json.dumps(resp) + "\n").encode())

    def close(self):
        self.closed = True
        try:
            self.sock.close()
        except OSError:
            pass


@pytest.fixture
def gui(tmp_path):
    log = tmp_path / "vivado.log"
    log.write_text("# Vivado GUI log\nold stuff\n", encoding="utf-8")
    fake = FakeGui(log)
    state = {
        "host": "127.0.0.1", "port": fake.port, "token": TOKEN, "pid": 4242,
        "console_log": str(log), "gui": True,
    }  # fmt: skip
    (tmp_path / "gui_session.json").write_text(json.dumps(state), encoding="utf-8")
    yield fake
    fake.close()


def _session(tmp_path, **kw) -> VivadoNativeTCPSession:
    s = VivadoNativeTCPSession(log_dir=str(tmp_path), port=1, console_settle=0.5, **kw)

    def no(*_a, **_k):
        raise AssertionError("must not launch or kill for the GUI")

    s._launch = no  # type: ignore[method-assign]
    s._kill_pid = no  # type: ignore[method-assign]
    s._kill_tree = no  # type: ignore[method-assign]
    return s


def test_auto_attaches_to_offered_gui_and_captures_console(tmp_path, gui):
    s = _session(tmp_path)
    s.start()
    assert s.is_gui and s.port == gui.port
    env = s.run_detailed("get_projects")
    assert env["status"] == "ok" and env["result"] == "gui:get_projects"
    assert "from the gui" in env["console"] and "old stuff" not in env["console"]
    st = s.status()
    assert st["gui"] is True and st["window"] == "gui" and st["pid"] == 4242


def test_stop_only_detaches(tmp_path, gui):
    s = _session(tmp_path)
    s.start()
    out = s.stop()
    assert out["stopped"] and out["how"] == "detached"
    assert "source -notrace {" in out["note"]
    assert any(r.get("op") == "exit" for r in gui.requests)
    assert not (tmp_path / "gui_session.json").exists()
    assert not s.is_gui and s.port == 1  # back to the MCP's own address


def test_stop_refuses_while_gui_busy(tmp_path, gui):
    s = _session(tmp_path)
    s.start()
    gui.busy = threading.Event()
    gui.busy.set()
    s._hung = {"since": 0, "command": "launch_runs -wait"}
    out = s.stop()
    assert out["stopped"] is False and "not killed" in out["error"]
    assert s.is_gui  # still connected


def test_gui_only_without_offer_explains(tmp_path):
    s = _session(tmp_path, gui=True)
    with pytest.raises(VivadoNativeTCPError) as exc:
        s.start()
    assert "Tcl Console" in str(exc.value) and "vivado_socket_server.tcl" in str(exc.value)


def test_stale_gui_state_is_removed_and_auto_falls_back(tmp_path):
    state = {"host": "127.0.0.1", "port": 1, "token": TOKEN, "pid": 1, "gui": True}
    (tmp_path / "gui_session.json").write_text(json.dumps(state), encoding="utf-8")
    s = VivadoNativeTCPSession(log_dir=str(tmp_path), port=1)
    launched = []
    s._launch = lambda: launched.append(1)  # type: ignore[method-assign]
    s.start()
    assert launched == [1]
    assert not (tmp_path / "gui_session.json").exists()


def test_gui_false_ignores_offer(tmp_path, gui):
    s = _session(tmp_path, gui=False)
    launched = []
    s._launch = lambda: launched.append(1)  # type: ignore[method-assign]
    s.start()
    assert launched == [1] and not s.is_gui
    assert not any(r.get("op") == "exec" for r in gui.requests)


def test_hints_never_offer_kill_in_gui(tmp_path, gui):
    s = _session(tmp_path)
    s.start()
    assert "cannot kill" in s._cancel_hint()


def test_get_session_switches_target(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "_session", None)
    monkeypatch.setenv("VIVADO_MCP_LOG_DIR", str(tmp_path))
    first = server.get_session()
    assert first.gui_mode is None
    assert server.get_session().gui_mode is None  # no gui argument: no switch
    second = server.get_session(gui=True)
    assert second is not first and second.gui_mode is True
    monkeypatch.setattr(server, "_session", None)


def test_tcl_server_gui_mode_does_not_block_or_exit():
    path = Path(server.__file__).with_name("vivado_socket_server.tcl")
    tcl = path.read_text(encoding="utf-8").replace("\r\n", "\n")
    assert "if {!$::vss_gui} {\n    vwait ::_vss_never\n}" in tcl
    assert "gui_session.json" in tcl and "::rdi::get_log_filename" in tcl
    shutdown = tcl[tcl.index("proc vss_shutdown") : tcl.index("# -- GUI mode: state file")]
    assert shutdown.index("if {$::vss_gui}") < shutdown.index("catch {exit}")
    # GUI mode never reuses inherited port/token variables
    gui_block = tcl[tcl.index("# Never reuse inherited") :][:400]
    assert "set ::vss_port 0" in gui_block and "set ::vss_token [vss_make_token]" in gui_block


def test_closed_gui_is_reported_and_never_silently_replaced(tmp_path, gui):
    s = _session(tmp_path)
    s.start()
    gui.close()  # the user closes Vivado without vss_shutdown (state file stays)
    st = s.status()
    assert st["alive"] is False and st["gui"] is False and st["gui_closed"] is True
    assert "Nothing was switched" in st["note"]
    # a tool needing Vivado (implicit start): error, no switch to another Vivado
    with pytest.raises(VivadoNativeTCPError) as exc:
        server._ensure_started(s)
    assert "is gone" in str(exc.value) and "source -notrace" in str(exc.value)
    with pytest.raises(VivadoNativeTCPError):
        s.start(implicit=True)  # still refuses on the next call
    # an explicit start_session continues normally: stale GUI state removed, then launch
    launched = []
    s._launch = lambda: launched.append(1)  # type: ignore[method-assign]
    s.start()
    assert launched == [1] and not s.is_gui and s.port == 1
    assert not (tmp_path / "gui_session.json").exists()
