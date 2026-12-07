"""An ordinary scheduled line change continues the same reservation."""
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

with TemporaryDirectory() as temp:
    root = Path(temp)
    state = root / "cabinet"
    old, new, ticket = (str(root / name) for name in ("old.json", "new.json", "ticket.json"))

    def run(command, *args):
        p = subprocess.run([sys.executable, "-B", "-m", "anon_station", command,
                            "--state", str(state), *args], check=True, capture_output=True, text=True)
        return json.loads(p.stdout)

    run("init", "--slots", "1")
    run("roundtrip", "--channel", "gallery-one", "--out", old)
    reservation = run("ask", "--witness", old, "--segments", "2", "--ticket-out", ticket)
    assert reservation["seat_held"] is True
    run("write", "--ticket-file", ticket, "--witness", old, "--index", "0", "--data", "clip-")
    run("roundtrip", "--channel", "gallery-two", "--out", new)
    run("migrate", "--ticket-file", ticket, "--witness", new)
    run("write", "--ticket-file", ticket, "--witness", new, "--index", "1", "--data", "demo")
    result = run("deliver", "--ticket-file", ticket, "--signoff", "local demonstration")
    assert result["artifact"]["assembled"] == "clip-demo"
    assert run("inspect", "--json")["slots"][0]["state"] == "delivered"
    print("One partly written receipt crosses a scheduled local line change and is delivered.")
