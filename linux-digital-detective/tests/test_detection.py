import os
import subprocess
import sys
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

import config
from api import app as api
from collector import agent, forensic_capture
from storage import append_jsonl, read_jsonl


def reading(age_seconds=0, **extra):
    taken = datetime.now(timezone.utc) - timedelta(seconds=age_seconds)
    return {"timestamp": taken.isoformat(), "cpu_percent": 5, "memory_percent": 5,
            "disk_percent": 5, "service_running": True, "port_listening": True, **extra}


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(api, "METRICS_FILE", tmp_path / "metrics.jsonl")
    monkeypatch.setattr(api, "INCIDENTS_FILE", tmp_path / "incidents.jsonl")
    return TestClient(api.app)


def test_busiest_process_is_ranked_first():
    # One worker per core would be needed to beat other load; one is enough in CI.
    burner = subprocess.Popen([sys.executable, "-c", "while True: pass"])
    try:
        top = forensic_capture.top_processes(5)
    finally:
        burner.kill()
    found = [p for p in top if p["pid"] == burner.pid]
    assert found and found[0]["cpu_percent"] > 20


@pytest.mark.parametrize("row,expected", [
    (reading(), "healthy"),
    (reading(cpu_percent=99), "degraded"),
    (reading(service_running=False), "degraded"),
    (reading(age_seconds=7200), "stale"),
])
def test_status(client, row, expected):
    append_jsonl(api.METRICS_FILE, row)
    assert client.get("/api/status").json()["status"] == expected
    assert client.get("/api/summary").json()["status"] == expected
    assert f"ldd_agent_up {0 if expected == 'stale' else 1}" in client.get("/metrics").text


def test_password(client, monkeypatch):
    monkeypatch.setattr(api, "settings", replace(api.settings, password="s3cret"))
    assert client.get("/api/status").status_code == 401
    assert client.get("/api/status", auth=("me", "wrong")).status_code == 401
    assert client.get("/api/status", headers={"Authorization": "Basic !"}).status_code == 401
    assert client.get("/api/status", auth=("me", "s3cret")).status_code == 200


def test_each_incident_type_gets_its_own_evidence(tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "INCIDENTS_FILE", tmp_path / "incidents.jsonl")
    monkeypatch.setattr(agent, "capture", lambda kind, *a: agent.ROOT / f"{kind}.json")
    writer = agent.IncidentWriter()
    first = writer.write("SERVICE_DOWN", "high", "x", forensic=True)
    other = writer.write("PORT_DOWN", "high", "x", forensic=True)
    repeat = writer.write("PORT_DOWN", "high", "x", forensic=True)
    assert "forensic_file" in first and "forensic_file" in other
    assert "forensic_file" not in repeat


def test_value_hovering_on_the_threshold_does_not_flap():
    states, high = [], False
    for value in (84, 86, 84, 86, 81, 79):
        high = agent.next_high_state(high, value, 85)
        states.append(high)
    assert states == [False, True, True, True, True, False]


def test_env_file_is_loaded_and_shell_wins(tmp_path, monkeypatch):
    monkeypatch.setenv("LDD_TEST_A", "shell")
    monkeypatch.setenv("LDD_TEST_B", "x")
    monkeypatch.delenv("LDD_TEST_B")
    env = tmp_path / ".env"
    env.write_text("# note\nLDD_TEST_A=file\nLDD_TEST_B='file'\n")
    config.load_env_file(env)
    assert os.environ["LDD_TEST_A"] == "shell"
    assert os.environ["LDD_TEST_B"] == "file"


def test_rotation_keeps_history_readable_and_archives_bounded(tmp_path):
    path = tmp_path / "metrics.jsonl"
    for n in range(12):
        append_jsonl(path, {"n": n}, max_mb=0)
    assert [r["n"] for r in read_jsonl(path, 2)] == [10, 11]
    assert len(list((tmp_path / "archive").iterdir())) == 5


def test_full_disk_still_alerts_and_keeps_running(monkeypatch):
    def full(*_args, **_kwargs):
        raise OSError(28, "No space left on device")
    sent = []
    monkeypatch.setattr(agent, "append_jsonl", full)
    monkeypatch.setattr(agent, "capture", full)
    monkeypatch.setattr(agent, "send", lambda url, incident: sent.append(incident["type"]))
    agent.IncidentWriter().write("HIGH_DISK", "critical", "x", forensic=True)
    assert sent == ["HIGH_DISK"]
