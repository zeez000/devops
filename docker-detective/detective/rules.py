"""Turn the facts about a dead container into a verdict a person can act on.

Every function here is pure: facts in, verdict out. No Docker, no database.
"""
import re
from dataclasses import asdict, dataclass, field

CERTAIN, LIKELY, UNSURE = "certain", "likely", "unsure"


@dataclass
class Facts:
    name: str
    exit_code: int = 0
    oom: bool = False
    signals: list[int] = field(default_factory=list)  # sent through Docker this run
    start_error: str = ""
    logs: list[str] = field(default_factory=list)
    memory_limit: int = 0
    last_memory: int = 0
    log_lost: bool = False  # the container was removed before its log could be read
    log_problem: str = ""  # why the log could not be read, if it could not
    signals_known: bool = True  # False when the death happened while we were not watching
    target_states: dict[str, str] = field(default_factory=dict)  # container name -> state


@dataclass
class Verdict:
    code: str
    title: str
    severity: str  # critical, high, low
    confidence: str
    because: list[str]
    fix: list[str]

    def dict(self) -> dict:
        return asdict(self)


def mb(value: int) -> str:
    return f"{value / 1048576:.0f} MB"


# (code, title, pattern, what to try). The first group, if any, fills {0}.
LOG_CLUES = [
    ("port-in-use", "The port it wants is already in use",
     r"EADDRINUSE|address already in use|Only one usage of each socket address",
     ["Find what already uses the port, or give this app a different one.",
      "Check that the app is not being started twice inside the same container."]),
    ("disk-full", "The disk is full",
     r"ENOSPC|no space left on device|disk quota exceeded",
     ["Free some space. `docker system df` shows what Docker itself is using.",
      "Limit log size with the `max-size` logging option."]),
    ("app-out-of-memory", "The app ran out of its own memory",
     r"java\.lang\.OutOfMemoryError|JavaScript heap out of memory|^MemoryError|Allowed memory size of \d+ bytes exhausted",
     ["Raise the app's own memory setting (for example -Xmx or --max-old-space-size).",
      "If usage only ever climbs, look for a memory leak."]),
    ("wrong-architecture", "The image is built for a different processor",
     r"exec format error",
     ["Rebuild for this machine: `docker build --platform linux/amd64` (or linux/arm64).",
      "If it is a script, make sure its first line is a valid `#!` line."]),
    ("login-refused", "Another service refused its login",
     r"password authentication failed|Access denied for user|authentication failed|WRONGPASS|NOAUTH|invalid (?:username or )?password",
     ["Compare the user name and password with the ones the other service was created with.",
      "Databases keep their first password in their volume. Changing the variable later does not change it."]),
    ("missing-setting", "A required setting is missing",
     r"((?:missing|required|must (?:be )?set|not set|undefined).{0,40}(?:env|environment|variable|config)|(?:env|environment) ?(?:variable)?.{0,60}(?:missing|required|not set|must be set|not defined|is not specified)|KeyError: '[A-Z][A-Z0-9_]+'|password (?:option )?is not specified|you (?:must|need to) specify)",
     ["Add the missing variable to `environment:` or your `.env` file, then recreate the container."]),
    ("missing-module", "A code dependency is missing from the image",
     r"(?:ModuleNotFoundError: No module named|Cannot find module|ImportError:.*No module named|cannot load such file --|ClassNotFoundException:)\s*['\"]?([\w@./-]+)",
     ["Add `{0}` to your dependency file and rebuild the image.",
      "If you mount your code over the app folder, check the mount is not hiding installed packages."]),
    ("cannot-find-host", "It cannot find another service by name",
     r"(?:getaddrinfo (?:ENOTFOUND|EAI_AGAIN)|could not translate host name|Name or service not known|Temporary failure in name resolution|no such host|Could not resolve host:?)\s*['\"]?([\w.-]*)",
     ["Put both containers on the same Docker network.",
      "Use the service name from your compose file as the host name."]),
    ("cannot-connect", "It could not reach another service",
     r"ECONNREFUSED|connection refused|could not connect to server|Can't connect to (?:MySQL|local) server|Connection timed out|ETIMEDOUT",
     ["Check that the other service is running and has finished starting.",
      "Inside a container, `localhost` means the container itself. Use the other service's name.",
      "Add a health check and `depends_on: condition: service_healthy`."]),
    ("no-permission", "It is not allowed to use a file or port",
     r"EACCES|EPERM|permission denied|Operation not permitted",
     ["Check who owns the mounted folder, and which user the container runs as.",
      "Ports below 1024 may need extra rights. A higher port avoids that."]),
    ("missing-file", "A file it needs is not there",
     r"ENOENT|No such file or directory|FileNotFoundError|can't open file|cannot open",
     ["Check the path, and that the file is copied into the image or mounted.",
      "On Windows, a script saved with CRLF line endings also gives this error."]),
    ("bad-config", "Its configuration has a mistake",
     r"syntax error|SyntaxError|YAMLException|yaml\.scanner|invalid config|config file error|configuration (?:file )?.*(?:invalid|test failed)|\[emerg\]",
     ["Fix the line named in the log, then start the container again."]),
]
LOG_CLUES = [(c, t, re.compile(p, re.I), f) for c, t, p, f in LOG_CLUES]
ERROR_LINE = re.compile(r"error|exception|fatal|panic|traceback|failed", re.I)


def shorten(line: str, limit: int = 220) -> str:
    line = line.strip()
    return line if len(line) <= limit else line[: limit - 1] + "…"


def find_clue(logs: list[str]):
    """Closest known message to the end of the log: the last thing said matters most."""
    for line in reversed(logs[-60:]):
        for code, title, pattern, fix in LOG_CLUES:
            match = pattern.search(line)
            if match:
                found = (match.group(1) or "") if pattern.groups else ""
                return code, title, line, found, fix
    return None


FINAL_ERROR = re.compile(r"^(?:[\w.]+(?:Error|Exception)\b.*|(?:fatal|panic)\b.*)", re.I)


def overtaken(logs: list[str], line: str) -> bool:
    """True when a separate error came well after the known message.

    An app may warn "connection refused" for an hour and then die of something else.
    Errors caused by each other are printed together, or say so.
    """
    recent = [entry for entry in logs[-60:] if entry.strip()]
    after = recent[len(recent) - recent[::-1].index(line):] if line in recent else []
    if any("above exception" in entry or "Caused by" in entry for entry in after):
        return False
    return any(FINAL_ERROR.search(entry.strip()) for entry in after[10:])


def last_error_line(logs: list[str]) -> str:
    recent = [line for line in logs[-60:] if line.strip()]
    for line in reversed(recent):
        if ERROR_LINE.search(line):
            return line
    return recent[-1] if recent else ""


def explain_start_error(facts: Facts) -> Verdict:
    error = facts.start_error
    because = [f"Docker's own error: {shorten(error, 400)}"]
    low = error.lower()
    if "port is already allocated" in low or "address already in use" in low or "ports are not available" in low:
        port = re.search(r":(\d+)(?: failed|:| ->|$)", error)
        name = f"Port {port.group(1)}" if port else "The port"
        return Verdict("host-port-taken", f"{name} on this machine is already taken", "high", CERTAIN, because,
                       ["`docker ps` shows whether another container publishes this port.",
                        "Stop the other program, or change the left-hand number in `ports:`."])
    if "exec format error" in low:
        return Verdict("wrong-architecture", "The image is built for a different processor", "high", CERTAIN,
                       because, list(LOG_CLUES[3][3]))
    if "executable file not found" in low or ("exec" in low and "no such file or directory" in low):
        command = re.search(r'exec:? "?([^":]+)"?', error)
        what = f"`{command.group(1)}`" if command else "Its start command"
        return Verdict("command-not-found", f"{what} does not exist in the image", "high", CERTAIN, because,
                       ["Check the spelling of `CMD`, `ENTRYPOINT` or `command:`.",
                        "Check the program is installed in the final stage of the Dockerfile.",
                        "On Windows, a script saved with CRLF line endings also gives this error."])
    if "permission denied" in low:
        return Verdict("command-not-allowed", "Its start command is not executable", "high", CERTAIN, because,
                       ["Add `RUN chmod +x <file>` to the Dockerfile, or start it through its interpreter."])
    if "network" in low and "not found" in low:
        return Verdict("network-missing", "The Docker network it uses no longer exists", "high", CERTAIN, because,
                       ["Recreate it: `docker compose up -d --force-recreate`."])
    if "mount" in low:
        return Verdict("mount-failed", "One of its folders could not be mounted", "high", CERTAIN, because,
                       ["Check the left-hand path in `volumes:` exists, and is a file or folder as expected."])
    return Verdict("start-failed", "Docker could not start it", "high", CERTAIN, because,
                   ["Fix what Docker's message describes, then start it again."])


def explain(facts: Facts) -> Verdict | None:
    """Return a verdict, or None when the container simply finished or was stopped."""
    if facts.start_error:
        return explain_start_error(facts)

    code, signals = facts.exit_code, facts.signals

    if facts.oom:
        because = ["Docker set the out-of-memory flag for this container."]
        if facts.memory_limit:
            because.append(f"It is limited to {mb(facts.memory_limit)} of memory.")
        else:
            because.append("It has no memory limit, so the whole machine was running out.")
        if facts.last_memory:
            because.append(f"The last reading before it died was {mb(facts.last_memory)}.")
        return Verdict(
            "out-of-memory", "It ran out of memory and was killed", "critical", CERTAIN, because,
            ["Look at the memory line. A steady climb suggests a leak; a sudden jump suggests one large task.",
             "If the app really needs more, raise `mem_limit`." if facts.memory_limit
             else "Set `mem_limit` on your containers so one cannot starve the others."])

    if signals:
        if 9 in signals and any(s != 9 for s in signals):
            return Verdict(
                "ignored-stop", "It ignored the request to stop, so Docker killed it", "low", CERTAIN,
                ["Someone asked it to stop, it was still running when the grace period ended, and Docker sent SIGKILL."],
                ["Handle SIGTERM in the app so it can finish its work.",
                 "Use `CMD [\"app\"]` rather than `CMD app`, or set `init: true`, so the app receives the signal.",
                 "If it only needs longer, raise `stop_grace_period`."])
        return None  # someone stopped it on purpose

    if code == 0 or (code in (130, 143) and not facts.signals_known):
        return None

    clue = find_clue(facts.logs)
    if clue and code != 137 and code != 139 and overtaken(facts.logs, clue[2]):
        final = last_error_line(facts.logs)
        return Verdict("app-error", "The app stopped with an error", "high", UNSURE,
                       [f"It exited with code {code}.", f"The last error in its log: {shorten(final)}",
                        f"Earlier it also said: {shorten(clue[2])}"],
                       ["Start with the last error. The earlier message may be unrelated."])
    if clue and code != 137:
        key, title, line, found, fix = clue
        because = [f"It exited with code {code}.", f"Near the end of its log: {shorten(line)}"]
        fix = [step.format(found or "the missing package") for step in fix]
        confidence = LIKELY
        if key in ("cannot-connect", "cannot-find-host"):
            for target, state in facts.target_states.items():
                if re.search(rf"(?<![\w-]){re.escape(target)}(?![\w-])", line) and state != "running":
                    because.append(f"The container `{target}` is not running (state: {state}).")
                    fix.insert(0, f"Start `{target}` first. This failure is probably a side effect.")
                    confidence = CERTAIN
        return Verdict(key, title, "high", confidence, because, fix)

    if code == 137 and not facts.signals_known:
        return Verdict("killed-unseen", "It was killed while Docker Detective was not watching", "low", UNSURE,
                       ["It was killed with SIGKILL (exit code 137), and Docker did not report an out-of-memory kill.",
                        "This is normal after `docker kill`, a slow `docker stop`, or a restart of the machine."],
                       ["If nobody stopped it, look in the machine's own log from that time."])
    if code == 137:
        because = ["It was killed with SIGKILL (exit code 137), and Docker did not report an out-of-memory kill."]
        because.append("The kill was not sent through Docker.")
        return Verdict("killed-outside", "Something outside Docker killed it", "high", UNSURE, because,
                       ["On Linux, run `sudo dmesg | grep -i -E 'killed process|oom'` to see if the machine ran out of memory.",
                        "Check for a person or script that kills processes directly."])
    if code == 139:
        return Verdict("segfault", "It crashed inside native code", "critical", LIKELY,
                       ["Exit code 139 means a segmentation fault: a program touched memory it should not."],
                       ["Undo the most recent image or library upgrade and see if it stops.",
                        "On Alpine images, try the Debian-based version. Some native packages misbehave on musl."])
    if code == 134:
        return Verdict("aborted", "The program aborted itself", "critical", LIKELY,
                       ["Exit code 134 means the program called abort(), usually after a failed internal check."]
                       + ([f"Near the end of its log: {shorten(last_error_line(facts.logs))}"] if facts.logs else []),
                       ["Read the log just above the end. The failed check is normally printed there."])
    if code in (126, 127):
        return Verdict("command-not-found", "A command in its start script does not exist or cannot run", "high", LIKELY,
                       [f"Exit code {code} is what a shell returns for this."]
                       + ([f"Last log line: {shorten(facts.logs[-1])}"] if facts.logs else []),
                       ["Check the start script for a misspelt or uninstalled command."])
    line = last_error_line(facts.logs)
    if line:
        return Verdict("app-error", "The app stopped with an error", "high", UNSURE,
                       [f"It exited with code {code}.", f"The most telling log line: {shorten(line)}"],
                       ["Read its log from the first error onwards. Later errors are often side effects."])
    if facts.log_lost:
        return Verdict("log-lost", "It stopped with an error, and its log was deleted with it", "high", UNSURE,
                       [f"It exited with code {code}.", "The container was removed before its log could be read."],
                       ["Run it without `--rm`, so the log is still there after it fails."])
    if facts.log_problem:
        return Verdict("log-unreadable", "It stopped with an error, and its log could not be read", "high", UNSURE,
                       [f"It exited with code {code}.", facts.log_problem],
                       ["Try `docker logs` yourself. Some logging drivers do not let Docker read logs back; "
                        "`json-file` and `local` do."])
    return Verdict("silent-exit", "It stopped with an error and said nothing", "high", UNSURE,
                   [f"It exited with code {code} and wrote no log."],
                   ["Make the app log to standard output, not to a file inside the container.",
                    "Run it by hand to see what happens: `docker run --rm -it <image>`."])


def explain_unhealthy(output: str, failing: int) -> Verdict:
    because = [f"Its health check failed {failing} times in a row." if failing else "Its health check is failing."]
    if output.strip():
        because.append(f"The check said: {shorten(last_error_line(output.splitlines()))}")
    fix = ["The container is still running, so look at the log for what it is busy with or stuck on."]
    if re.search(r"(?:curl|wget).*not found|executable file not found", output, re.I):
        return Verdict("health-check-broken", "The health check itself is broken", "high", CERTAIN, because,
                       ["The tool used by the check is not installed in the image. Install it or use another check."])
    if re.search(r"exceeded timeout|timed out", output, re.I):
        fix.append("The check timed out. The app may be overloaded, or the check's `timeout` too short.")
    return Verdict("unhealthy", "It is running but failing its health check", "high", CERTAIN, because, fix)


def explain_child_oom(limit: int) -> Verdict:
    return Verdict("process-out-of-memory", "A process inside it was killed for using too much memory", "high", CERTAIN,
                   ["Docker reported an out-of-memory kill, but the container kept running.",
                    f"It is limited to {mb(limit)} of memory." if limit else "It has no memory limit."],
                   ["Expect missing workers or failed jobs. Run fewer workers, or raise `mem_limit`."])


SECRETS = [
    (re.compile(r"(\b[a-z][a-z0-9+.-]*://[^\s:/@]*:)[^\s@/]+(@)", re.I), r"\1***\2"),
    (re.compile(r"(\b(?:bearer|authorization:\s*basic)\s+)[a-z0-9._~+/=-]{8,}", re.I), r"\1***"),
    (re.compile(r"((?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key)[\"']?\s*[=:]\s*)(?:\"[^\"]*\"|'[^']*'|[^\s\"',;&]+)", re.I), r"\1***"),
    (re.compile(r"\beyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]*"), "***"),
    (re.compile(r"\b(?:AKIA[0-9A-Z]{16}|gh[pousr]_[A-Za-z0-9]{20,}|xox[abpr]-[\w-]{10,}|sk-[\w-]{20,})\b"), "***"),
]


def hide_secrets(text: str) -> str:
    for pattern, replacement in SECRETS:
        text = pattern.sub(replacement, text)
    return text
