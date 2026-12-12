import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_private_monitor_files_are_gitignored():
    ignored = [
        "data/monitor.db",
        "data/monitor.db-wal",
        "data/monitor.db-shm",
        "data/monitor.log",
        "data/exports/starlink-24h.csv",
        ".venv/bin/python",
        "notes.log",
        "cache.sqlite",
        "config.json",
    ]
    for rel in ignored:
        result = subprocess.run(["git", "check-ignore", "-q", rel], cwd=ROOT, check=False)
        assert result.returncode == 0, rel
    tracked = subprocess.run(["git", "check-ignore", "-q", "config.example.json"], cwd=ROOT, check=False)
    assert tracked.returncode != 0
