"""A live half-item holds its only cell until the scheduled expiry processing."""
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

with TemporaryDirectory() as temp:
    root = Path(temp)
    state = root / "cabinet"
    first, second, ticket = (str(root / name) for name in ("first.json", "second.json", "ticket.json"))
    now = 1764144000

    def run(command, *args, elapsed=0, expected=0):
        env = {**os.environ, "ANON_STATION_NOW": str(now + elapsed)}
        p = subprocess.run([sys.executable, "-B", "-m", "anon_station", command,
                            "--state", str(state), *args], env=env, capture_output=True, text=True)
        assert p.returncode == expected, p.stdout + p.stderr
        return json.loads(p.stdout)

    run("init", "--slots", "1", "--partial-ttl", "60")
    run("roundtrip", "--channel", "gallery-one", "--out", first)
    run("ask", "--witness", first, "--segments", "2", "--ticket-out", ticket)
    run("write", "--ticket-file", ticket, "--witness", first, "--index", "0", "--data", "demo")
    run("roundtrip", "--channel", "gallery-two", "--out", second, elapsed=40)
    blocked = run("ask", "--witness", second, "--segments", "1", elapsed=40, expected=3)
    assert blocked["code"] == "CABINET_FULL"
    assert run("reap", elapsed=40)["count"] == 0
    assert run("reap", elapsed=65)["count"] == 1
    admitted = run("ask", "--witness", second, "--segments", "1", elapsed=65)
    assert admitted["seat_held"] is True
    print("The pending half keeps the cell until reap; a second ordinary reservation can then start.")
