"""Shared stdlib helpers for ultra/: .env loader and SSE framing."""

import os


def load_env(path=".env"):
    """Minimal .env loader (dotenv-lite): KEY=value lines, `#` comments, optional
    surrounding quotes. Uses setdefault so real environment vars always win.
    Missing file is a no-op."""
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                v = v.strip().strip('"').strip("'")
                if k:
                    os.environ.setdefault(k, v)
    except FileNotFoundError:
        pass


def sse_start(h):
    h.send_response(200)
    h.send_header("Content-Type", "text/event-stream; charset=utf-8")
    h.send_header("Cache-Control", "no-cache")
    h.send_header("Connection", "close")
    h.send_header("X-Accel-Buffering", "no")  # defense vs nginx re-buffering SSE
    h.end_headers()
    h.close_connection = True


def sse(h, event, data):
    """Emit one SSE event. Returns False if the client has disconnected."""
    msg = f"event: {event}\n"
    for line in str(data).split("\n"):
        msg += f"data: {line}\n"
    msg += "\n"
    try:
        h.wfile.write(msg.encode("utf-8"))
        h.wfile.flush()
        return True
    except (BrokenPipeError, ConnectionResetError, ValueError):
        return False


def sse_fail(h, msg):
    sse(h, "failed", msg)
    sse(h, "done", "end")
