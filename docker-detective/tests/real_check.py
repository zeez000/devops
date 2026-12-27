"""Break real containers and check the verdicts, through the running app.

Start the app first with DD_PASSWORD set, then:  python tests/real_check.py
Set REAL_CHECK=local to use only python:3.12-slim. CI runs everything.
"""
import http.cookiejar
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

URL = os.getenv("DD_URL", "http://localhost:8090")
LOCAL = os.getenv("REAL_CHECK") == "local"
PY = "python:3.12-slim"
web = urllib.request.build_opener(
    urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()), urllib.request.ProxyHandler({}))
tmp = Path(tempfile.mkdtemp())
tmp.chmod(0o755)
(tmp / "nginx.conf").write_text("events {}\nhttp { server { listen 80 } }\n")
(tmp / "redis.conf").write_text("maxmemory lots\n")
for file in tmp.iterdir():
    file.chmod(0o644)


def docker(*args: str, check: bool = True) -> str:
    done = subprocess.run(["docker", *args], capture_output=True, text=True)
    if check and done.returncode:
        sys.exit(f"docker {' '.join(args)}\n{done.stderr}")
    return done.stdout.strip()


def api(path: str, body: dict | None = None) -> dict:
    data = json.dumps(body).encode() if body else None
    return json.load(web.open(urllib.request.Request(
        f"{URL}/api/{path}", data=data, headers={"Content-Type": "application/json"}), timeout=10))


# name: (expected case code or None, docker run arguments)
CRASHES = {
    "t-python-module": ("missing-module", [PY, "python", "-c", "import flask"]),
    "t-python-refused": ("cannot-connect", [PY, "python", "-c",
                                            "import socket; socket.create_connection(('127.0.0.1', 5432))"]),
    "t-setting": ("missing-setting", [PY, "python", "-c", "import os; os.environ['DATABASE_URL']"]),
    "t-segfault": ("segfault", [PY, "python", "-c", "import ctypes; ctypes.string_at(0)"]),
    "t-oom": ("out-of-memory", ["-m", "64m", "--memory-swap", "64m", PY, "python", "-c",
                                "x = []\nwhile True: x.append(bytearray(4 << 20))"]),
    "t-typo": ("command-not-found", [PY, "pyhton"]),
    "t-loop": ("app-error", ["--restart", "on-failure:4", PY, "python", "-c", "raise ValueError('bad')"]),
    "t-finishes": ("finishes-at-once", ["--restart", "always", PY, "python", "-c", "print('done')"]),
    "t-removed": ("log-lost", ["--rm", PY, "python", "-c", "raise SystemExit(3)"]),
    "t-job": (None, [PY, "python", "-c", "print('done')"]),
}
if not LOCAL:
    CRASHES |= {
        "t-postgres": ("missing-setting", ["postgres:17-alpine"]),
        "t-mysql": ("missing-setting", ["mysql:8.4"]),
        "t-nginx": ("bad-config", ["-v", f"{tmp}/nginx.conf:/etc/nginx/nginx.conf:ro", "nginx:alpine"]),
        "t-redis": ("bad-config", ["-v", f"{tmp}/redis.conf:/r.conf:ro", "redis:alpine", "redis-server", "/r.conf"]),
        "t-node-module": ("missing-module", ["node:22-alpine", "node", "-e", "require('express')"]),
        "t-node-refused": ("cannot-connect", ["node:22-alpine", "node", "-e", "require('net').connect(5432)"]),
        "t-node-host": ("cannot-find-host", ["node:22-alpine", "node", "-e", "require('net').connect(5432, 'nosuchdb')"]),
        "t-node-port": ("port-in-use", ["node:22-alpine", "node", "-e",
                                        "for (let i = 0; i < 2; i++) require('http').createServer().listen(3000)"]),
        "t-node-heap": ("app-out-of-memory", ["node:22-alpine", "node", "--max-old-space-size=20", "-e",
                                              "const a = []; for (;;) a.push(new Array(1e4).fill(1.5))"]),
    }
STOPS = {"t-stop-py": [PY, "python", "-c", "import signal, time; signal.signal(15, lambda *a: exit(0)); time.sleep(999)"]}
if not LOCAL:
    STOPS |= {"t-stop-nginx": ["nginx:alpine"], "t-stop-redis": ["redis:alpine"],
              "t-stop-postgres": ["-e", "POSTGRES_PASSWORD=x", "postgres:17-alpine"]}


# Fast crashes and restarts are where Docker's own timing gets untidy.
FAST = [f"t-fast-{n}" for n in range(30)]


def cases() -> dict[str, list[dict]]:
    found: dict[str, list[dict]] = {}
    for case in api("overview")["cases"]:
        found.setdefault(case["name"], []).append(case)
    return found


def main() -> None:
    names = [*CRASHES, *STOPS, *FAST, "t-gap", "t-heals"]
    docker("rm", "-f", *names, check=False)
    api("login", {"password": os.environ["DD_PASSWORD"]})
    for name, (_, args) in CRASHES.items():
        docker("run", "-d", "--name", name, *args, check=False)
    for name, args in STOPS.items():
        docker("run", "-d", "--name", name, *args)
    docker("run", "-d", "--name", "t-heals", "--restart", "on-failure", PY, "python", "-c",
           "import os, time\nif os.path.exists('/ok'): time.sleep(999)\nopen('/ok', 'w'); raise ValueError('first try')")
    for name in FAST:
        docker("run", "-d", "--name", name, "--restart", "on-failure:3", PY, "sh", "-c",
               'n=0; [ -f /n ] && read n < /n; echo $((n+1)) > /n; echo "ValueError: run $n"; exit 1')
        if name == FAST[20]:  # lose the connection to Docker in the middle of it
            docker("restart", "-t", "1", "docker-detective-docker-proxy-1")
    time.sleep(10)
    docker("stop", *STOPS)

    # The connection to Docker breaks, a container dies meanwhile, the connection returns.
    docker("restart", "-t", "1", "docker-detective-docker-proxy-1")
    docker("run", "-d", "--name", "t-gap", PY, "python", "-c", "import flask")

    wanted = {name: code for name, (code, _) in CRASHES.items() if code} | {
        "t-gap": "missing-module", "t-heals": "app-error"} | dict.fromkeys(FAST, "app-error")
    deadline = time.time() + 120
    while time.time() < deadline:
        found = cases()
        if all(name in found for name in wanted) and found["t-heals"][0]["status"] == "recovered":
            break
        time.sleep(3)
    problems = []
    for name, code in wanted.items():
        got = [c["code"] for c in found.get(name, [])]
        print(f"{'ok   ' if got == [code] else 'WRONG'} {name}: {', '.join(got) or 'no case'}")
        if got != [code]:
            problems.append(name)
            for case in found.get(name, []):
                print("\n".join(api(f"cases/{case['id']}")["evidence"]["logs"][-15:]))
    for name in [*STOPS, "t-job"]:
        if name in found:
            problems.append(name)
            print(f"WRONG {name}: opened a case: {found[name][0]['title']}")
        else:
            print(f"ok    {name}: no case, as it should be")
    fast = [api(f"cases/{found[n][0]['id']}") for n in FAST if n in found]
    checks = {
        "every fast restart is counted": [c["count"] for c in fast] == [4] * len(FAST),
        "evidence holds only its own run": all(
            [line.split(" ", 1)[1] for line in c["evidence"]["logs"]] == ["ValueError: run 0"] for c in fast),
        "a crash loop is one case": found["t-loop"][0]["loop"] == 1 and found["t-loop"][0]["count"] == 5,
        "a healed container is recovered": found["t-heals"][0]["status"] == "recovered",
        "no crash was counted twice": all(found[n][0]["count"] == 1 for n in ("t-segfault", "t-gap", "t-typo") if n in found),
    }
    for text, fine in checks.items():
        print(f"{'ok   ' if fine else 'WRONG'} {text}")
    docker("rm", "-f", *names, check=False)
    if problems or not all(checks.values()):
        sys.exit("Some verdicts are wrong.")


if __name__ == "__main__":
    main()
