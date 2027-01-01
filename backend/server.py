"""Entry point for the backend process that Electron starts.

Listens on a free localhost port and prints `SHAREFOLIO_PORT=<port>` to stdout,
which electron/main.js reads. Exits when the process that started it goes away,
so a crashed Electron never leaves a backend running.

With `--mcp` it is the MCP server that Claude Desktop starts instead, see mcp_server.py.
"""

import multiprocessing

multiprocessing.freeze_support()  # must be first: stops PyInstaller subprocesses re-running this file

import os
import socket
import sys
import threading
import time


def _exit_with_parent() -> None:
    parent = os.getppid()

    def _watch() -> None:
        if sys.platform == "win32":
            import ctypes

            SYNCHRONIZE, INFINITE = 0x00100000, 0xFFFFFFFF
            kernel32 = ctypes.WinDLL("kernel32")
            kernel32.OpenProcess.restype = ctypes.c_void_p
            kernel32.WaitForSingleObject.argtypes = (ctypes.c_void_p, ctypes.c_uint32)
            handle = kernel32.OpenProcess(SYNCHRONIZE, False, parent)
            if not handle:
                return
            kernel32.WaitForSingleObject(handle, INFINITE)
        else:
            while os.getppid() == parent:
                time.sleep(1)
        os._exit(0)

    threading.Thread(target=_watch, daemon=True).start()


def main() -> None:
    import uvicorn

    from app import app

    _exit_with_parent()

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", int(os.environ.get("SHAREFOLIO_PORT", "0"))))
    sock.listen(128)  # connections queue here until uvicorn starts accepting
    print(f"SHAREFOLIO_PORT={sock.getsockname()[1]}", flush=True)

    config = uvicorn.Config(app, log_level="warning", timeout_graceful_shutdown=2)
    uvicorn.Server(config).run(sockets=[sock])


if __name__ == "__main__":
    if "--mcp" in sys.argv[1:]:
        import mcp_server

        mcp_server.main()
    else:
        main()
