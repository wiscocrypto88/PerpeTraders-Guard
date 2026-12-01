#!/usr/bin/env python3
"""Try the Guard with no account or key: a fake MyFundedPerps API whose 50K challenge slides
toward its daily loss limit and back every 4 minutes, so you can watch the warnings fire.

    python demo.py        then open http://127.0.0.1:8798/
"""
import os
import sys
import tempfile
import threading

import guard
import mock_mfp


def main():
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    mock_mfp.start(8789)
    threading.Thread(target=mock_mfp.drift, daemon=True).start()
    env = {"MFP_API_KEY": mock_mfp.KEY, "MFP_API_BASE": "http://127.0.0.1:8789",
           "GUARD_DATA_DIR": os.path.join(tempfile.gettempdir(), "perpetraders-guard-demo"),
           "GUARD_POLL_SECONDS": "2", "GUARD_JOURNAL_SECONDS": "10",
           "GUARD_NO_BROWSER": "1" if "--no-browser" in sys.argv else ""}
    cfg = guard.Config(env)
    g = guard.Guard(cfg)
    g.refresh_accounts()
    guard.serve(g, cfg.port)
    url = f"http://127.0.0.1:{cfg.port}/"
    print(f"Perpetraders Guard DEMO (fake data) - open {url}   Ctrl+C to quit", flush=True)
    if cfg.open_browser:
        import webbrowser
        webbrowser.open(url)
    try:
        g.run()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
