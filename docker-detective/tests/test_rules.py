import pytest

from detective.rules import Facts, explain, explain_unhealthy, hide_secrets


def code(**facts):
    verdict = explain(Facts(name="app", **facts))
    return verdict and verdict.code


@pytest.mark.parametrize("facts,expected", [
    (dict(exit_code=0), None),
    (dict(exit_code=143, signals=[15]), None),
    (dict(exit_code=0, signals=[15]), None),
    (dict(exit_code=137, signals=[9]), None),                       # docker kill
    (dict(exit_code=1, signals=[15], logs=["error: x"]), None),     # asked to stop, exits 1
    (dict(exit_code=143, signals_known=False), None),
    (dict(exit_code=137, oom=True), "out-of-memory"),
    (dict(exit_code=137, oom=True, signals=[15]), "out-of-memory"),
    (dict(exit_code=137, signals=[15, 9]), "ignored-stop"),
    (dict(exit_code=137), "killed-outside"),
    (dict(exit_code=137, signals_known=False), "killed-unseen"),
    (dict(exit_code=139), "segfault"),
    (dict(exit_code=134), "aborted"),
    (dict(exit_code=127, logs=["./run.sh: line 3: jq: not found"]), "command-not-found"),
    (dict(exit_code=1), "silent-exit"),
    (dict(exit_code=1, log_lost=True), "log-lost"),
    (dict(exit_code=1, logs=["ValueError: bad thing"]), "app-error"),
])
def test_exit(facts, expected):
    assert code(**facts) == expected


@pytest.mark.parametrize("line,expected", [
    ("Error: listen EADDRINUSE: address already in use :::3000", "port-in-use"),
    ("OSError: [Errno 28] No space left on device", "disk-full"),
    ("FATAL ERROR: Reached heap limit Allocation failed - JavaScript heap out of memory", "app-out-of-memory"),
    ("exec /entrypoint.sh: exec format error", "wrong-architecture"),
    ('FATAL:  password authentication failed for user "app"', "login-refused"),
    ("KeyError: 'DATABASE_URL'", "missing-setting"),
    ("Error: Database is uninitialized and superuser password is not specified", "missing-setting"),
    ("ModuleNotFoundError: No module named 'flask'", "missing-module"),
    ("Error: Cannot find module 'express'", "missing-module"),
    ("Error: getaddrinfo ENOTFOUND db", "cannot-find-host"),
    ("connect ECONNREFUSED 172.18.0.2:5432", "cannot-connect"),
    ("PermissionError: [Errno 13] Permission denied: '/data/x'", "no-permission"),
    ("python: can't open file '/app/main.py': [Errno 2] No such file or directory", "missing-file"),
    ('nginx: [emerg] unexpected "}" in /etc/nginx/nginx.conf:12', "bad-config"),
])
def test_log_clues(line, expected):
    assert code(exit_code=1, logs=["Starting", line]) == expected


def test_names_the_missing_package():
    verdict = explain(Facts("a", exit_code=1, logs=["ModuleNotFoundError: No module named 'flask'"]))
    assert "`flask`" in verdict.fix[0]


def test_the_last_message_wins():
    assert code(exit_code=1, logs=["open x: permission denied", "connect ECONNREFUSED db:5432"]) == "cannot-connect"


def test_blames_the_dependency_only_when_it_is_down():
    logs = ["could not connect to server: Connection refused, host db"]
    down = explain(Facts("api", exit_code=1, logs=logs, target_states={"db": "exited"}))
    assert down.confidence == "certain" and "Start `db` first" in down.fix[0]
    up = explain(Facts("api", exit_code=1, logs=logs, target_states={"db": "running"}))
    assert up.confidence == "likely"
    other = explain(Facts("api", exit_code=1, logs=logs, target_states={"db-backup": "exited"}))
    assert other.confidence == "likely"


@pytest.mark.parametrize("error,expected,text", [
    ("driver failed programming external connectivity on endpoint p2 (38ab): Bind for 0.0.0.0:7777 failed: port is already allocated",
     "host-port-taken", "7777"),
    ('OCI runtime create failed: runc create failed: unable to start container process: error during container init: exec: "nosuchcmd": executable file not found in $PATH',
     "command-not-found", "nosuchcmd"),
    ('error during container init: exec: "/etc/passwd": permission denied', "command-not-allowed", ""),
    ("exec /app: exec format error", "wrong-architecture", ""),
    ("something new", "start-failed", ""),
])
def test_start_errors(error, expected, text):
    verdict = explain(Facts("a", exit_code=128, start_error=error))
    assert verdict.code == expected and text in verdict.title


def test_health():
    assert explain_unhealthy("connection refused", 3).code == "unhealthy"
    assert explain_unhealthy("/bin/sh: curl: not found", 3).code == "health-check-broken"


@pytest.mark.parametrize("text,gone,kept", [
    ("postgres://app:hunter2@db:5432/x", "hunter2", "@db:5432/x"),
    ("DB_PASSWORD=hunter2 ok", "hunter2", "ok"),
    ('{"api_key": "abc123", "n": 1}', "abc123", '"n": 1'),
    ('password: "two words" end', "words", "end"),
    ("jwt eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.abc_-9 ok", "eyJ", "ok"),
    ("Authorization: Bearer abcdef123456", "abcdef123456", "Authorization"),
    ("--token=abc run", "abc", "run"),
])
def test_secrets_are_masked(text, gone, kept):
    out = hide_secrets(text)
    assert gone not in out and kept in out


def test_an_old_warning_does_not_hide_the_final_error():
    noise = [f"handled request {n}" for n in range(15)]
    logs = ["cache: connection refused, retrying", *noise, "Traceback (most recent call last):", "ValueError: bad price"]
    verdict = explain(Facts("a", exit_code=1, logs=logs))
    assert verdict.code == "app-error" and "bad price" in verdict.because[1] and "refused" in verdict.because[2]


def test_an_error_caused_by_the_known_one_still_counts():
    logs = ["ConnectionRefusedError: [Errno 111] Connection refused",
            "During handling of the above exception, another exception occurred:",
            *["  File x"] * 20, "app.StartupError: giving up"]
    assert explain(Facts("a", exit_code=1, logs=logs)).code == "cannot-connect"
