"""Launch the control panel. One command, then open the browser.

    python scripts/control_panel.py

Binds to 127.0.0.1 on purpose: the panel can start a process that writes into
a live business inbox, so it should not be reachable from the network without
authentication in front of it. Pass --host 0.0.0.0 only if you have added that.
"""
import argparse, pathlib, sys, webbrowser, threading, time

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--no-browser", action="store_true")
    a = ap.parse_args()

    try:
        import uvicorn
    except ImportError:
        sys.exit("uvicorn is required:  pip install fastapi uvicorn")

    url = f"http://{'localhost' if a.host=='127.0.0.1' else a.host}:{a.port}"
    if not a.no_browser:
        threading.Timer(1.5, lambda: webbrowser.open(url)).start()
    print(f"\n  Control panel:  {url}\n  Press Ctrl+C to close it.\n")
    uvicorn.run("control:app", host=a.host, port=a.port, log_level="warning")

if __name__ == "__main__":
    main()
