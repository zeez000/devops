import json
import time
from datetime import datetime, timezone

import docker
import pytest
import requests
from fastapi.testclient import TestClient

from detective import alerts
from detective import watcher as watcher_module
from detective.app import create_app
from detective.config import Settings
from detective.rules import Facts, explain
from detective.store import Store
from detective.watcher import Watcher, describe_changes, identity_of, parse_time


class NoDocker:
    connected, problem, containers = False, "Docker is not answering.", []

    def start(self): pass
    def stop(self): pass


@pytest.fixture
def settings(tmp_path):
    return Settings(data_dir=tmp_path, password="right")


@pytest.fixture
def store(settings):
    return Store(settings.data_dir / "t.db")


def file_case(store, identity="shop/api/1", exit_code=139, at=None, loop=False, **extra):
    verdict = explain(Facts("api", exit_code=exit_code, **extra)).dict()
    evidence = {"verdict": verdict, "changes": None, "logs": ["1.0 hello"], "container": "shop-api-1", "related": []}
    return store.report(identity=identity, container_id="c", name="api", project="shop", image="i",
                        verdict=verdict, evidence=evidence, at=at or time.time(), loop=loop)


def test_everything_needs_a_login(settings, store):
    case, _ = file_case(store)
    with TestClient(create_app(settings, NoDocker(), store)) as client:
        for path in ("overview", f"cases/{case['id']}", f"cases/{case['id']}/report"):
            assert client.get(f"/api/{path}").status_code == 401
        assert client.post(f"/api/cases/{case['id']}/close").status_code == 401
        assert client.post("/api/login", json={"password": "wrong"}).status_code == 401
        client.cookies.set("dd_session", "9999999999.forged")
        assert client.get("/api/overview").status_code == 401
        client.cookies.clear()

        assert client.post("/api/login", json={"password": "right"}).status_code == 200
        assert client.get("/api/overview").json()["cases"][0]["id"] == case["id"]
        assert "# api: It crashed inside native code" in client.get(f"/api/cases/{case['id']}/report").text
        assert client.post(f"/api/cases/{case['id']}/close").status_code == 200
        assert client.get(f"/api/cases/{case['id']}").json()["status"] == "closed"
        assert client.get("/api/cases/999").status_code == 404


def test_password_guessing_is_slowed(settings, store):
    with TestClient(create_app(settings, NoDocker(), store)) as client:
        codes = [client.post("/api/login", json={"password": "x"}).status_code for _ in range(11)]
    assert codes == [401] * 10 + [429]


def test_health_reports_lost_docker(settings, store):
    with TestClient(create_app(settings, NoDocker(), store)) as client:
        assert client.get("/healthz").status_code == 503


def test_generated_password_survives_restart(tmp_path):
    assert Settings(data_dir=tmp_path, password="").password == Settings(data_dir=tmp_path, password="").password


def test_repeats_join_one_case(store):
    assert [file_case(store)[1], file_case(store)[1], file_case(store, loop=True)[1], file_case(store, loop=True)[1]] \
        == ["opened", "", "looping", ""]
    assert len(store.cases()) == 1 and store.cases()[0]["count"] == 4
    store.finish(1, "recovered")
    assert file_case(store)[1] == "opened"


def test_a_death_is_claimed_once(store):
    assert store.claim_death("k", "a", 1) and not store.claim_death("k", "a", 1)


def test_low_severity_is_noted_not_open(store):
    file_case(store, exit_code=137, signals=[15, 9])
    file_case(store, exit_code=137, signals=[15, 9])
    assert store.open_cases() == [] and store.cases()[0]["status"] == "noted" and store.cases()[0]["count"] == 2


def test_docker_times():
    assert parse_time("0001-01-01T00:00:00Z") == 0
    assert parse_time("1970-01-01T00:01:00.5Z") == 60.5
    assert parse_time("1970-01-01T00:01:00.123456789Z") == pytest.approx(60.123456)
    assert parse_time("1970-01-01T05:31:00.5+05:30") == 60.5
    assert parse_time("1970-01-01T05:31:00+05:30") == 60


def test_setup_never_holds_secret_values(settings, store):
    watcher = Watcher(settings, store)
    info = {"Config": {"Image": "i", "Env": ["DB_PASSWORD=hunter2"], "Cmd": ["run", "--token=abc123"]}}
    old = watcher._setup(info)
    assert "hunter2" not in json.dumps(old) and "abc123" not in json.dumps(old)
    info["Config"]["Env"] = ["DB_PASSWORD=other", "NEW=1"]
    info["HostConfig"] = {"Memory": 64 << 20}
    assert describe_changes(old, watcher._setup(info)) == [
        "Variable DB_PASSWORD has a new value", "Variable NEW was added", "Memory limit changed from none to 64 MB"]


@pytest.mark.parametrize("url,key", [
    ("https://discord.com/api/webhooks/1/x", "content"), ("https://hooks.slack.com/services/x", "text"),
    ("https://example.com/hook", "case"),
])
def test_alert_shapes(settings, store, url, key):
    settings.webhook, settings.telegram_token, settings.telegram_chat = url, "T", "5"
    hook, telegram = alerts.requests_for(settings, file_case(store)[0], "opened")
    assert key in json.loads(hook[2])
    assert telegram[1].endswith("/botT/sendMessage") and json.loads(telegram[2])["chat_id"] == "5"


class FakeDocker:
    """Just enough of docker.APIClient to investigate one death."""

    def __init__(self, info, log=b"", others=()):
        self.api, self.info, self.log, self.others = self, info, log, list(others)

    def inspect_container(self, cid): return self.info
    def logs(self, cid, **_): return self.log
    def containers(self, all): return self.others


def die(settings, store, info, log=b"", code=1, before=()):
    watcher = Watcher(settings, store, connect=lambda: FakeDocker(info, log))
    actor = {"ID": "c" * 64, "Attributes": {"exitCode": str(code), "name": "app", "image": "i"}}
    for action, extra in before:
        watcher.on_event({"Action": action, "Actor": {"ID": "c" * 64, "Attributes": extra}, "timeNano": 99e9})
    watcher.on_event({"Action": "die", "Actor": actor, "timeNano": 100e9})
    watcher.on_event({"Action": "die", "Actor": actor, "timeNano": 100e9})  # the stream may repeat itself
    watcher.pool.shutdown(wait=True)
    return store.cases()


def info(**host):
    return {"Name": "/app", "Config": {"Image": "i", "Labels": {}}, "HostConfig": host,
            "State": {"Status": "exited", "Running": False, "ExitCode": 1, "OOMKilled": False, "Error": "",
                      "StartedAt": "1970-01-01T00:01:00Z", "FinishedAt": "1970-01-01T00:01:40Z"}}


def test_only_the_log_of_this_run_is_kept(settings, store):
    log = (b"1970-01-01T00:00:50Z old run\n1970-01-01T00:01:39Z ValueError: this run\n"
           b"1970-01-01T00:02:00Z next run\n")
    cases = die(settings, store, info(), log)
    assert len(cases) == 1 and cases[0]["count"] == 1
    assert store.case(cases[0]["id"])["evidence"]["logs"] == ["99.000 ValueError: this run"]


def test_removed_container_is_not_called_silent(settings, store):
    assert die(settings, store, info(AutoRemove=True))[0]["code"] == "log-lost"


def test_stopping_a_container_opens_nothing(settings, store):
    assert die(settings, store, info(), code=143, before=[("kill", {"signal": "15"})]) == []


def test_reload_signal_does_not_excuse_a_crash(settings, store):
    assert die(settings, store, info(), code=139, before=[("kill", {"signal": "1"})])[0]["code"] == "segfault"


def test_oom_event_counts_even_if_the_flag_is_gone(settings, store):
    assert die(settings, store, info(), code=137, before=[("oom", {})])[0]["code"] == "out-of-memory"


def test_replayed_event_after_a_regular_look_is_not_counted_twice(settings, store):
    details = info()
    fake = FakeDocker(details, b"1970-01-01T00:01:39Z ValueError: x\n")
    watcher = Watcher(settings, store, connect=lambda: fake)
    item = {"Id": "c" * 64, "State": "exited", "Status": "Exited (1) 5 minutes ago", "Created": 0}
    watcher._check_ended(item, now=400)
    watcher.on_event({"Action": "die", "timeNano": 100e9 + 3e6,
                      "Actor": {"ID": "c" * 64, "Attributes": {"exitCode": "1", "name": "app"}}})
    watcher.pool.shutdown(wait=True)
    assert [c["count"] for c in store.cases()] == [1]


def test_restarting_by_hand_is_not_a_loop(settings, store):
    details = info()
    watcher = Watcher(settings, store, connect=lambda: FakeDocker(details, b"1970-01-01T00:01:39Z ValueError: x\n"))

    def event(action, at, **attributes):
        watcher.on_event({"Action": action, "timeNano": int(at * 1e9),
                          "Actor": {"ID": "c" * 64, "Attributes": {"name": "app", **attributes}}})
    for at in (10, 20, 30):
        event("kill", at, signal="15")
        event("die", at + 1, exitCode="143")
    event("die", 100, exitCode="1")
    watcher.pool.shutdown(wait=True)
    assert [(c["count"], c["loop"]) for c in store.cases()] == [(1, 0)]


def test_an_old_stop_request_does_not_excuse_a_crash(settings, store):
    details = info()
    watcher = Watcher(settings, store, connect=lambda: FakeDocker(details))
    for action, at, extra in (("kill", 1000, {"signal": "15"}), ("die", 9000, {"exitCode": "139"})):
        watcher.on_event({"Action": action, "timeNano": int(at * 1e9), "Actor": {"ID": "c" * 64, "Attributes": extra}})
    watcher.pool.shutdown(wait=True)
    assert store.cases()[0]["code"] == "segfault"


def listing(state="running", status="Up 5 minutes"):
    return {"Id": "c" * 64, "Names": ["/app"], "Labels": {}, "State": state, "Status": status, "Created": 0}


def test_unhealthy_before_we_started_is_found_once(settings, store):
    details = info()
    details["State"]["Health"] = {"FailingStreak": 3, "Log": [{"Output": "refused"}]}
    fake = FakeDocker(details, others=[listing(status="Up 5 minutes (unhealthy)")])
    for _ in range(2):  # the second one stands for a restart of Docker Detective
        watcher = Watcher(settings, store)
        watcher.client = fake
        watcher.look()
        watcher.look()
        watcher.pool.shutdown(wait=True)
    assert [(c["code"], c["count"]) for c in store.cases()] == [("unhealthy", 1)]


def test_same_death_again_during_a_gap_is_found(settings, store):
    details = info()
    fake = FakeDocker(details, others=[listing("exited", "Exited (1) 5 minutes ago")])
    watcher = Watcher(settings, store)
    watcher.client = fake
    details["State"]["FinishedAt"] = stamp(-100)
    watcher.look()
    details["State"]["FinishedAt"] = stamp(-20)
    watcher._settled.clear()  # what a new event stream does
    watcher.look()
    watcher.look()
    assert [c["count"] for c in store.cases()] == [2]


def stamp(offset):
    return datetime.fromtimestamp(time.time() + offset, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def test_old_failed_starts_are_ignored_at_first_but_new_ones_are_not(settings, store):
    details = info()
    details["State"].update(Error="port is already allocated", FinishedAt=stamp(-9 * 86400))
    watcher = Watcher(settings, store)
    watcher.client = FakeDocker(details, others=[listing("exited", "Exited (128) 9 days ago")])
    watcher.look()
    assert store.cases() == []
    details["State"]["Error"] = "exec format error"  # someone tried to start it again
    watcher._settled.clear()
    watcher.look()
    assert store.cases()[0]["code"] == "wrong-architecture" and time.time() - store.cases()[0]["first_at"] < 5


def test_cases_of_removed_containers_close_after_a_day(settings, store):
    file_case(store, at=time.time() - 90000)
    file_case(store, identity="other", at=time.time() - 3600)
    watcher = Watcher(settings, store)
    watcher.client = FakeDocker({})
    watcher.look()
    assert {c["identity"]: c["status"] for c in store.cases()} == {"shop/api/1": "closed", "other": "open"}


def test_who_is_who():
    compose = {"com.docker.compose.project": "shop", "com.docker.compose.service": "api"}
    assert identity_of(compose, "shop-api-1")[0] == "shop/api/1"
    assert identity_of({**compose, "com.docker.compose.oneoff": "True"}, "shop-api-run-1a")[0] == "shop-api-run-1a"
    assert identity_of({"com.docker.swarm.task.name": "shop_api.2.x8f"}, "shop_api.2.x8f")[1] == "shop_api.2"


def test_a_log_that_arrives_late_is_waited_for(settings, store, monkeypatch):
    monkeypatch.setattr(watcher_module, "LOG_RETRIES", (0, 0))
    details, now = info(), time.time()
    details["State"].update(StartedAt=stamp(-1), FinishedAt=stamp(0))
    fake = FakeDocker(details)
    answers = [requests.ConnectionError(), b"", b"", f"{stamp(0)} ModuleNotFoundError: No module named 'x'\n".encode()]

    def logs(cid, **_):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer
    fake.logs = logs
    watcher = Watcher(settings, store, connect=lambda: fake)
    watcher.on_event({"Action": "die", "timeNano": int(now * 1e9),
                      "Actor": {"ID": "c" * 64, "Attributes": {"exitCode": "1", "name": "app"}}})
    watcher.pool.shutdown(wait=True)
    assert store.cases()[0]["code"] == "missing-module"


def test_event_that_failed_on_a_lost_connection_is_asked_for_again(settings, store):
    fake = FakeDocker(info())
    watcher = Watcher(settings, store, connect=lambda: fake)
    die = {"Action": "die", "timeNano": 100 * 10**9,
           "Actor": {"ID": "c" * 64, "Attributes": {"exitCode": "139", "name": "app"}}}

    def broken(cid):
        raise requests.ConnectionError
    working, fake.inspect_container = fake.inspect_container, broken
    with pytest.raises(requests.ConnectionError):
        watcher.on_event(die)
    assert watcher.last_event == 0
    fake.inspect_container = working
    watcher.on_event(die)
    watcher.pool.shutdown(wait=True)
    assert watcher.last_event > 100 and [c["code"] for c in store.cases()] == ["segfault"]


def test_log_written_before_the_start_event_belongs_to_this_run(settings, store):
    fake = FakeDocker(info(), b"1970-01-01T00:01:05Z ModuleNotFoundError: No module named 'x'\n")
    watcher = Watcher(settings, store, connect=lambda: fake)
    for action, at in (("start", 70), ("die", 100)):  # Docker sent "start" 10 seconds late
        watcher.on_event({"Action": action, "timeNano": at * 10**9,
                          "Actor": {"ID": "c" * 64, "Attributes": {"exitCode": "1", "name": "app"}}})
    watcher.pool.shutdown(wait=True)
    assert store.cases()[0]["code"] == "missing-module"


def test_every_death_in_a_fast_loop_is_counted(settings, store):
    details = info()
    details["State"]["FinishedAt"] = "1970-01-01T00:01:40.5Z"  # Docker is already at the third death
    watcher = Watcher(settings, store, connect=lambda: FakeDocker(details, b"1970-01-01T00:01:40Z ValueError: x\n"))
    for at in (100.0, 100.25, 100.501):
        watcher.on_event({"Action": "die", "timeNano": int(at * 1e9),
                          "Actor": {"ID": "c" * 64, "Attributes": {"exitCode": "1", "name": "app"}}})
    watcher.pool.shutdown(wait=True)
    assert sum(c["count"] for c in store.cases()) == 3


def test_unreadable_log_is_not_called_silent(settings, store):
    fake = FakeDocker(info())

    def refuse(cid, **_):
        raise docker.errors.APIError("x", explanation="configured logging driver does not support reading")
    fake.logs = refuse
    watcher = Watcher(settings, store, connect=lambda: fake)
    watcher.on_event({"Action": "die", "timeNano": 100 * 10**9,
                      "Actor": {"ID": "c" * 64, "Attributes": {"exitCode": "1", "name": "app"}}})
    watcher.pool.shutdown(wait=True)
    case = store.case(store.cases()[0]["id"])
    assert case["code"] == "log-unreadable" and "does not support reading" in case["evidence"]["verdict"]["because"][1]
