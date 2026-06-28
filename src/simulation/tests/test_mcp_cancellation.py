"""
Integration test: forced cancellation of the MCP server must (a) shut the server
down cleanly (exit code 0, no SIGABRT / hang) and (b) fire the `/abort` flare so
the Audio Daemon drops the microphone.

This is a hardware/integration test: it boots the real Audio Daemon and opens the
real microphone, so run it on a configured macOS machine with the project's
Python environment, e.g.

    "~/Library/Application Support/VoiceMCP/venv/bin/python" \
        src/simulation/tests/test_mcp_cancellation.py

It uses `sys.executable`, so whichever interpreter you launch it with is the one
used for the server and daemon subprocesses (that interpreter must have the
project requirements installed).
"""
import subprocess
import json
import time
import signal
import os
import sys
import socket
import threading

PY = sys.executable
REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
SRC_DIR = os.path.join(REPO_ROOT, "src")
SERVER = os.path.join(SRC_DIR, "mcp_server.py")
SUPPORT = os.path.expanduser("~/Library/Application Support/VoiceMCP")
SOCKET_PATH = os.path.join(SUPPORT, "daemon.sock")
LOG_PATH = os.path.join(SUPPORT, "logs", "telemetry.log")


def daemon_health():
    """Minimal Unix-socket GET /health (avoids importing mcp_server's import-time
    side effects into this process)."""
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(2.0)
        s.connect(SOCKET_PATH)
        s.sendall(b"GET /health HTTP/1.0\r\nHost: localhost\r\n\r\n")
        buf = b""
        while True:
            chunk = s.recv(4096)
            if not chunk:
                break
            buf += chunk
        s.close()
        body = buf.split(b"\r\n\r\n", 1)[-1]
        return json.loads(body.decode() or "{}")
    except Exception:
        return None


def wait_until(predicate, timeout, interval=0.5):
    deadline = time.time() + timeout
    while time.time() < deadline:
        val = predicate()
        if val:
            return val
        time.sleep(interval)
    return predicate()


def log_size():
    try:
        return os.path.getsize(LOG_PATH)
    except OSError:
        return 0


def log_since(offset):
    try:
        with open(LOG_PATH, "r") as f:
            f.seek(offset)
            return f.read()
    except OSError:
        return ""


def fail(msg, code=1):
    print(f"\n❌ AUTOMATED TEST FAILED: {msg}")
    sys.exit(code)


# 1. Boot the Audio Daemon and wait until it is actually READY (models loaded).
print("Ensuring Audio Daemon is running...")
subprocess.run([
    PY, "-c",
    f"import sys; sys.path.insert(0, {SRC_DIR!r}); "
    "import mcp_server; mcp_server.ensure_daemon_running()",
])

print("Waiting for daemon to report READY (this can take a while on first run "
      "while models download)...")
ready = wait_until(
    lambda: (daemon_health() or {}).get("daemon_status") == "READY",
    timeout=600,
)
if not ready:
    fail("Audio Daemon never reached READY state.")
print("Daemon is READY.")

print("\n--- Starting Mock MCP Client Test ---")

# 2. Launch the MCP Server, piping stdio so we can speak JSON-RPC to it.
mcp_process = subprocess.Popen(
    [PY, SERVER],
    stdin=subprocess.PIPE,
    stdout=subprocess.PIPE,
    stderr=subprocess.PIPE,
)

# Drain the server's stdout/stderr so it never blocks on a full pipe.
_stderr_lines = []
def _drain(stream, sink=None):
    for line in iter(stream.readline, b""):
        if sink is not None:
            sink.append(line.decode(errors="replace"))
threading.Thread(target=_drain, args=(mcp_process.stdout,), daemon=True).start()
threading.Thread(target=_drain, args=(mcp_process.stderr, _stderr_lines), daemon=True).start()

def send(obj):
    mcp_process.stdin.write((json.dumps(obj) + "\n").encode())
    mcp_process.stdin.flush()

# 3. Complete the MCP initialize handshake (tool calls before this are rejected).
send({
    "jsonrpc": "2.0", "id": 1, "method": "initialize",
    "params": {
        "protocolVersion": "2024-11-05",
        "capabilities": {},
        "clientInfo": {"name": "cancellation-test", "version": "1.0"},
    },
})
time.sleep(1.0)
send({"jsonrpc": "2.0", "method": "notifications/initialized"})
time.sleep(0.3)

# Record where the telemetry log ends now, so we only inspect lines from this run.
log_offset = log_size()

# 4. Call voice_converse so the daemon opens the microphone.
print("Sending voice_converse tool call to MCP Server...")
send({
    "jsonrpc": "2.0", "id": 2, "method": "tools/call",
    "params": {
        "name": "voice_converse",
        "arguments": {
            "text_to_speak": "I am a test script. Please cancel me.",
            "expect_reply": True,
        },
    },
})

# 5. Wait until the daemon has actually opened the microphone.
print("Waiting for the Audio Daemon to open the microphone...")
mic_started = wait_until(
    lambda: "LiveMicrophone stream started" in log_since(log_offset),
    timeout=30,
)
if not mic_started:
    print("⚠️  Microphone never opened; SIGTERM will still be tested but the "
          "mic-drop check cannot pass.")

# 6. Send SIGTERM, exactly like a CLI forced cancellation.
print("Sending SIGTERM to MCP Server (Simulating forced cancellation)...")
mcp_process.send_signal(signal.SIGTERM)

try:
    returncode = mcp_process.wait(timeout=10)
except subprocess.TimeoutExpired:
    mcp_process.kill()
    mcp_process.wait()
    fail("MCP Server hung on SIGTERM and had to be killed (broken shutdown).")

print(f"MCP Server exited with code: {returncode}")

# 7. Verify clean shutdown + abort telemetry.
print("\n--- Verifying Shutdown and Audio Daemon Telemetry ---")
time.sleep(1)  # let the daemon flush its abort logs
text = log_since(log_offset)
abort_received = "Received /abort command" in text
mic_stopped = "LiveMicrophone stream stopped" in text

clean_exit = (returncode == 0)
print(f"  clean exit (code 0)     : {clean_exit}")
print(f"  microphone opened       : {bool(mic_started)}")
print(f"  abort received by daemon: {abort_received}")
print(f"  microphone dropped      : {mic_stopped}")

if clean_exit and abort_received and mic_stopped:
    print("\n✅ AUTOMATED TEST PASSED: The MCP Server shut down cleanly and the "
          "dying server fired the /abort flare, so the Audio Daemon dropped the "
          "microphone!")
    sys.exit(0)

if not clean_exit:
    detail = (f"signal {-returncode}" if returncode < 0 else f"code {returncode}")
    print(f"\n  [!] MCP Server did not exit cleanly ({detail}).")
    if _stderr_lines:
        print("  Last server stderr lines:")
        for line in _stderr_lines[-8:]:
            print("    > " + line.rstrip())
fail("The shutdown/abort sequence did not complete as expected.")
