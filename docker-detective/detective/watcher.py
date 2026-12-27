"""Watch the Docker engine and open a case for every container that dies badly.

Two sources are combined, because neither is enough alone:
  * the event stream says what happened and who asked for it, immediately;
  * a regular look at the container list finds what events miss: containers that
    never managed to start, and deaths while Docker Detective was not running.
"""
import hashlib
import hmac
import re
import threading
import time
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import docker
import requests
from docker.errors import APIError, DockerException, NotFound

from . import alerts, rules
from .config import Settings
from .store import Store

HISTORY = 120          # memory readings kept per container
REMOVED = "The container was removed"
OFFLINE = "Docker was not answering when the log was needed."
CATCH_UP = 24 * 3600   # how far back to look for deaths after starting
LOOP_WINDOW, LOOP_DEATHS = 300, 3
STOP_MEMORY = 600      # a stop request older than this does not explain a death
LOG_RETRIES = (0.7, 2.0)  # Docker may announce a death before the log is fully written
EVENT_TRIES = 5
PATIENCE = 60           # how long an investigation waits for a lost Docker to come back
SILENT = "The container wrote nothing to its log."
GONE_AFTER = 24 * 3600 # close a case when its container has not existed for this long
WANTED_EVENTS = ["start", "kill", "oom", "die", "destroy", "health_status"]
STOP_SIGNALS = {"SIGHUP": 1, "SIGINT": 2, "SIGQUIT": 3, "SIGKILL": 9, "SIGTERM": 15}


def parse_time(value: str | None) -> float:
    """Docker writes nanoseconds, and year 1 for "never"."""
    if not value or value.startswith("0001"):
        return 0.0
    whole, _, rest = value.rstrip("Z").partition(".")
    offset = ""
    match = re.search(r"[+-]\d\d:\d\d$", rest or whole)
    if match:
        offset = match.group(0)
        rest, whole = rest.replace(offset, ""), whole.replace(offset, "")
    stamp = f"{whole}.{(rest or '0')[:6]:0<6}{offset or '+00:00'}"
    return datetime.fromisoformat(stamp).timestamp()


def identity_of(labels: dict, name: str) -> tuple[str, str, str]:
    """A name that survives re-creating the container: (identity, shown name, project)."""
    project = labels.get("com.docker.compose.project", "")
    service = labels.get("com.docker.compose.service", "")
    # `docker compose run` makes one-off containers that share the service's labels.
    if project and service and labels.get("com.docker.compose.oneoff", "False") != "True":
        number = labels.get("com.docker.compose.container-number", "1")
        shown = service if number == "1" else f"{service} {number}"
        return f"{project}/{service}/{number}", shown, project
    task = labels.get("com.docker.swarm.task.name", "")
    if task.count(".") >= 2:  # service.slot.random: a new random part for every attempt
        shown = task.rsplit(".", 1)[0]
        return f"swarm/{shown}", shown, labels.get("com.docker.stack.namespace", "")
    return name, name, project


def memory_used(stats: dict) -> int:
    memory = stats.get("memory_stats") or {}
    detail = memory.get("stats") or {}
    cache = detail.get("inactive_file", detail.get("total_inactive_file", 0))
    # Windows containers report a private working set instead of usage.
    return max(0, memory.get("usage", memory.get("privateworkingset", 0)) - cache)


def cpu_percent(now: dict, before: dict | None) -> float:
    if not before:
        return 0.0
    try:
        used = now["cpu_usage"]["total_usage"] - before["cpu_usage"]["total_usage"]
        total = now["system_cpu_usage"] - before["system_cpu_usage"]
        cores = now.get("online_cpus") or len(now["cpu_usage"].get("percpu_usage") or [1])
    except KeyError:
        return 0.0
    return round(max(0.0, used / total * cores * 100), 1) if total > 0 else 0.0


class Lanes:
    """Threads that work side by side, but handle one container's deaths in order."""

    def __init__(self, count: int) -> None:
        self.lanes = [ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"case-{n}") for n in range(count)]

    def submit(self, cid: str, job, *args) -> None:
        self.lanes[hash(cid) % len(self.lanes)].submit(job, *args)

    def shutdown(self, wait: bool = True, cancel_futures: bool = False) -> None:
        for lane in self.lanes:
            lane.shutdown(wait=wait, cancel_futures=cancel_futures)


class Watcher:
    def __init__(self, settings: Settings, store: Store, connect=None) -> None:
        self.settings, self.store = settings, store
        self.connect = connect or (lambda: docker.from_env(timeout=20))
        self.client = None
        self.connected = False
        self.problem = "Connecting to Docker."
        self.stopping = threading.Event()
        self.history: dict[str, deque] = defaultdict(lambda: deque(maxlen=HISTORY))
        self.last_cpu: dict[str, dict] = {}
        self.signals: dict[str, list[tuple[int, float]]] = defaultdict(list)
        self.ended: dict[str, float] = {}  # last death of each container
        self.unhealthy: set[str] = set()  # already reported, until they get better
        self.first_look = True
        self.lock = threading.Lock()
        self.oom_seen: dict[str, float] = {}
        self.containers: list[dict] = []
        self._settled: dict[str, tuple] = {}  # stopped containers already looked at
        self.pool = Lanes(6)
        self.samplers = ThreadPoolExecutor(max_workers=6, thread_name_prefix="sampler")
        self.events = None
        self.last_event = 0.0
        self.failed_event = (0.0, 0)  # (its time, how often it failed)

    # --- running -----------------------------------------------------------
    def start(self) -> None:
        for job in (self._event_loop, self._look_loop):
            threading.Thread(target=job, daemon=True, name=job.__name__).start()

    def stop(self) -> None:
        self.stopping.set()
        if self.events:
            try:
                self.events.close()
            except Exception:
                pass
        for pool in (self.pool, self.samplers):
            pool.shutdown(wait=False, cancel_futures=True)

    def _event_loop(self) -> None:
        lost = False
        while not self.stopping.is_set():
            client = None
            try:
                client = self.connect()
                since = self.last_event or time.time()
                self.events = client.events(decode=True, since=f"{since:.6f}", filters={"type": "container", "event": WANTED_EVENTS})
                lost = False
                self._settled.clear()  # look again at everything that may have died meanwhile
                for event in self.events:
                    try:
                        self.on_event(event)
                    except (requests.RequestException, OSError):
                        # Docker went away in the middle of this event. Reconnect, and
                        # because it was not marked as done, Docker will send it again.
                        at = event.get("timeNano", 0)
                        tries = self.failed_event[1] + 1 if self.failed_event[0] == at else 1
                        self.failed_event = (at, tries)
                        if tries < EVENT_TRIES:
                            raise
                        self._event_done(event)
                    except Exception as exc:
                        self._event_done(event)
                        print(f"[watch] could not handle an event: {type(exc).__name__}: {exc}")
            except Exception as exc:
                if not lost and not self.stopping.is_set():
                    print(f"[watch] event stream lost: {type(exc).__name__}. Trying again every 2 seconds.")
                lost = True
            finally:
                if client:
                    client.close()
            self.stopping.wait(2)

    def _look_loop(self) -> None:
        pruned = 0.0
        while not self.stopping.is_set():
            began = time.monotonic()
            try:
                if self.client is None:
                    self.client = self.connect()
                self.look()
                if not self.connected:
                    print("[watch] connected to Docker")
                self.connected, self.problem = True, ""
                if time.time() - pruned > 3600:
                    self.store.prune(self.settings.keep_days)
                    pruned = time.time()
            except Exception as exc:
                if self.connected or self.client is None:
                    print(f"[watch] cannot reach Docker: {type(exc).__name__}: {exc}")
                self.connected, self.containers = False, []
                self.problem = "Docker is not answering. Check that Docker is running."
                if isinstance(exc, DockerException):
                    self.client = None
            self.stopping.wait(max(0.5, self.settings.sample_seconds - (time.monotonic() - began)))

    # --- events ------------------------------------------------------------
    def on_event(self, event: dict) -> None:
        action = event.get("Action", "")
        actor = event.get("Actor") or {}
        cid, attributes = actor.get("ID", ""), actor.get("Attributes") or {}
        at = event.get("timeNano", 0) / 1e9 or float(event.get("time", 0))
        if action == "start":
            self.signals.pop(cid, None)
            self.oom_seen.pop(cid, None)
            self._remember_setup(cid, at)
        elif action == "kill":
            self.signals[cid].append((int(attributes.get("signal") or 9), at))
        elif action == "oom":
            self.oom_seen[cid] = at
        elif action == "die":
            self._on_die(cid, attributes, at)
        elif action.startswith("health_status") and action.endswith("unhealthy"):
            self._report_unhealthy(cid, at)
        elif action == "destroy":
            for memory in (self.history, self.last_cpu, self.signals, self.oom_seen, self._settled, self.ended):
                memory.pop(cid, None)
            self.unhealthy.discard(cid)
        self._event_done(event)

    def _event_done(self, event: dict) -> None:
        """If the stream breaks, ask Docker for everything after this event."""
        at = event.get("timeNano", 0) / 1e9 or float(event.get("time", 0))
        self.last_event = max(self.last_event, at + 1e-6)

    def _guard(self, job, *args) -> None:
        try:
            job(*args)
        except NotFound:
            pass  # removed while we were looking
        except Exception as exc:
            print(f"[watch] {job.__name__} failed: {type(exc).__name__}: {exc}")

    def _inspect(self, cid: str) -> dict | None:
        try:
            return (self.client or self.connect()).api.inspect_container(cid)
        except NotFound:
            return None

    def _on_die(self, cid: str, attributes: dict, at: float) -> None:
        # Inspect right away: a restart policy may clear these details in 100 ms.
        info = self._inspect(cid) or {}
        state = info.get("State") or {}
        facts = {
            "exit_code": int(attributes.get("exitCode") or 0),
            "oom": bool(cid in self.oom_seen or (state.get("OOMKilled") and not state.get("Running"))),
            "signals": self._stop_signals([s for s, sent in self.signals.pop(cid, []) if at - sent < STOP_MEMORY], info),
        }
        self.oom_seen.pop(cid, None)
        samples = list(self.history.get(cid, ()))
        name = (info.get("Name") or attributes.get("name") or cid[:12]).lstrip("/")
        labels = (info.get("Config") or {}).get("Labels") or attributes
        key = f"{cid}|{at:.1f}"
        # The same death as the regular look would name it:
        finished = parse_time(state.get("FinishedAt"))
        # (A fast restart loop may already have moved on: then this time belongs to a later
        # death, which must stay free for its own event.)
        ours = self.ended.get(cid, 0) < finished <= at
        if ours and not self.store.claim_death(
                self._key(cid, state), identity_of(labels, name)[0] + "#seen", at):
            return
        # Stops that someone asked for must not add up to a "restart loop".
        counted_as = identity_of(labels, name)[0] + ("#stopped" if facts["signals"] else "")
        # The log of this run begins after the previous death. The "start" event is no use
        # here: Docker can send it after a fast container has already written its log.
        began = parse_time(state.get("StartedAt"))
        began = max(began - 1 if 0 < began <= at else 0, self.ended.get(cid, 0))
        self.ended[cid] = at
        if self.store.claim_death(key, counted_as, at):
            self.pool.submit(cid, self._guard, self._investigate, cid, info, name, labels,
                             attributes.get("image", ""), facts, samples, at, "", began)

    @staticmethod
    def _key(cid: str, state: dict) -> str:
        error = hashlib.sha256((state.get("Error") or "").encode()).hexdigest()[:12]
        return f"{cid}|{state.get('FinishedAt', '')}|{error}"

    @staticmethod
    def _stop_signals(sent: list[int], info: dict) -> list[int]:
        """Only signals that ask a container to end; others (reload, rotate logs) are routine."""
        wanted = {2, 3, 9, 15}
        custom = str((info.get("Config") or {}).get("StopSignal") or "")
        if custom:
            wanted.add(int(custom) if custom.isdigit() else STOP_SIGNALS.get(custom, 15))
            if not custom.isdigit() and custom not in STOP_SIGNALS:
                return [s if s in wanted else 15 for s in sent]
        return [s for s in sent if s in wanted]

    # --- regular look --------------------------------------------------------
    def look(self) -> None:
        listed = self.client.api.containers(all=True)
        now = time.time()
        running = [c for c in listed if c["State"] == "running"]
        latest = dict(zip([c["Id"] for c in running], self.samplers.map(self._sample, [c["Id"] for c in running])))

        shown = []
        for item in listed:
            name = (item.get("Names") or [item["Id"][:12]])[0].lstrip("/")
            identity, label, project = identity_of(item.get("Labels") or {}, name)
            reading = latest.get(item["Id"]) or {}
            shown.append({"id": item["Id"][:12], "identity": identity, "name": label, "full_name": name,
                          "project": project, "image": item.get("Image", ""), "state": item["State"],
                          "status": item.get("Status", ""), **reading})
        self.containers = sorted(shown, key=lambda c: (c["project"], c["name"]))

        for item in listed:
            if item["State"] in ("exited", "dead", "created"):
                self._guard(self._check_ended, item, now)
            else:
                self._settled.pop(item["Id"], None)
            if item["State"] == "running" and "(unhealthy)" in item.get("Status", ""):
                self._report_unhealthy(item["Id"], now, only_new=True)
            else:
                self.unhealthy.discard(item["Id"])
        self.first_look = False
        self._guard(self._check_child_oom, now)
        self._guard(self._check_recovered, listed, now)
        self._forget_removed({item["Id"] for item in listed}, now)

    def _forget_removed(self, existing: set[str], now: float) -> None:
        """Normally "destroy" events do this, but events can be missed."""
        for memory in (self.history, self.last_cpu, self._settled, self.signals, self.ended):
            for cid in [c for c in list(memory) if c not in existing]:
                last = self.history.get(cid)
                if (not last or now - last[-1][0] > 60) and now - self.ended.get(cid, 0) > 60:
                    memory.pop(cid, None)

    def _sample(self, cid: str) -> dict:
        try:
            stats = self.client.api.stats(cid, stream=False, one_shot=True)
        except Exception:
            return {}
        cpu_now = stats.get("cpu_stats") or {}
        cpu = cpu_percent(cpu_now, self.last_cpu.get(cid))
        self.last_cpu[cid] = cpu_now
        used, limit = memory_used(stats), (stats.get("memory_stats") or {}).get("limit", 0)
        if used:
            self.history[cid].append([round(time.time(), 1), cpu, used])
        return {"cpu": cpu, "memory": used, "memory_limit": limit}

    def _check_ended(self, item: dict, now: float) -> None:
        if item["State"] == "created" and self.first_look and now - item["Created"] > CATCH_UP:
            return
        cid = item["Id"]
        # Cheap test first, so old stopped containers are inspected only once per change.
        mark = (item["State"], re.sub(r"\d+ \w+ ago|About an? \w+ ago|Less than a second ago", "", item.get("Status", "")))
        if self._settled.get(cid) == mark:
            return
        info = self._inspect(cid)
        if not info:
            return
        state = info["State"]
        finished = parse_time(state.get("FinishedAt"))
        error = state.get("Error") or ""
        if state["Status"] == "created" and not error:
            return  # created, not started yet
        if not error and now - finished < 10:
            return  # the event stream knows more about this one; give it time
        self._settled[cid] = mark
        if finished and now - finished > CATCH_UP and (self.first_look or not error):
            return
        name = info["Name"].lstrip("/")
        labels = (info["Config"] or {}).get("Labels") or {}
        at = finished or parse_time(info.get("Created")) or now
        if error and not self.first_look:
            at = now  # Docker does not record when a start failed, but it was since the last look
        if not self.store.claim_death(self._key(cid, state), identity_of(labels, name)[0], at):
            return
        facts = {"exit_code": state.get("ExitCode", 0), "oom": bool(state.get("OOMKilled")), "signals": [],
                 "signals_known": False}
        self._investigate(cid, info, name, labels, info["Config"].get("Image", ""), facts,
                          list(self.history.get(cid, ())), at, error)

    def _check_child_oom(self, now: float) -> None:
        for cid, at in list(self.oom_seen.items()):
            if now - at < 10:
                continue
            self.oom_seen.pop(cid, None)
            info = self._inspect(cid)
            if info and info["State"]["Running"]:
                limit = (info.get("HostConfig") or {}).get("Memory") or 0
                self._open(cid, info, info["Name"].lstrip("/"), info["Config"].get("Labels") or {},
                           info["Config"].get("Image", ""), rules.explain_child_oom(limit),
                           self._logs(cid, 0, 0), list(self.history.get(cid, ())), at)

    def _check_recovered(self, listed: list[dict], now: float) -> None:
        running = {}
        for item in listed:
            if item["State"] == "running":
                name = (item.get("Names") or [""])[0].lstrip("/")
                running[identity_of(item.get("Labels") or {}, name)[0]] = item
        existing = {identity_of(i.get("Labels") or {}, (i.get("Names") or [""])[0].lstrip("/"))[0] for i in listed}
        for case in self.store.open_cases():
            item = running.get(case["identity"])
            if case["identity"] not in existing and now - case["last_at"] > GONE_AFTER:
                self.store.finish(case["id"], "closed")
                continue
            wait = self.settings.recovery_seconds * (10 if case["code"] == "process-out-of-memory" else 1)
            if not item or now - case["last_at"] < wait:
                continue
            if "unhealthy" in item.get("Status", "") or "health: starting" in item.get("Status", ""):
                continue
            info = self._inspect(item["Id"])
            if not info or now - parse_time(info["State"].get("StartedAt")) < self.settings.recovery_seconds:
                continue
            if self.store.finish(case["id"], "recovered"):
                print(f"[case {case['id']}] {case['name']} recovered")
                alerts.send(self.settings, case, "recovered")

    # --- investigating -------------------------------------------------------
    def _report_unhealthy(self, cid: str, at: float, only_new: bool = False) -> None:
        with self.lock:  # the events and the regular look can both notice it
            if cid in self.unhealthy:
                return
            self.unhealthy.add(cid)
        self.pool.submit(cid, self._guard, self._check_unhealthy, cid, at, only_new)

    def _check_unhealthy(self, cid: str, at: float, only_new: bool) -> None:
        try:
            self._on_unhealthy(cid, at, only_new)
        except Exception:
            self.unhealthy.discard(cid)  # not reported after all: the next look tries again
            raise

    def _on_unhealthy(self, cid: str, at: float, only_new: bool = False) -> None:
        info = self._inspect(cid)
        if not info:
            return
        identity = identity_of(info["Config"].get("Labels") or {}, info["Name"].lstrip("/"))[0]
        if only_new and any(c["identity"] == identity and c["code"] in ("unhealthy", "health-check-broken")
                            for c in self.store.open_cases()):
            return  # known from before a restart of Docker Detective
        health = info["State"].get("Health") or {}
        checks = health.get("Log") or []
        output = rules.hide_secrets((checks[-1].get("Output") or "") if checks else "")
        started = parse_time(info["State"].get("StartedAt"))
        self._open(cid, info, info["Name"].lstrip("/"), info["Config"].get("Labels") or {},
                   info["Config"].get("Image", ""), rules.explain_unhealthy(output, health.get("FailingStreak", 0)),
                   self._logs(cid, started, 0), list(self.history.get(cid, ())), at)

    def _investigate(self, cid, info, name, labels, image, facts, samples, at, start_error, began=0.0) -> None:
        host = info.get("HostConfig") or {}
        started = began or parse_time((info.get("State") or {}).get("StartedAt"))
        if started > at:  # already restarted: this is the start of the next run
            started = 0
        logs, note = ([], "") if start_error else self._settled_logs(cid, started, at)
        if not logs and not start_error and (host.get("AutoRemove") or not info):
            note = f"{REMOVED} before its log could be read."  # started with --rm
        said = [line.split(" ", 1)[-1] for line in logs]
        clue = rules.find_clue(said)
        needs_others = clue and clue[0] in ("cannot-connect", "cannot-find-host")
        verdict = rules.explain(rules.Facts(
            name=name, logs=said, start_error=rules.hide_secrets(start_error),
            memory_limit=host.get("Memory") or 0, last_memory=samples[-1][2] if samples else 0,
            target_states=self._neighbours(labels, name) if needs_others else {},
            log_lost=note.startswith(REMOVED), log_problem="" if note == SILENT else note, **facts))
        identity = identity_of(labels, name)[0]
        loop = self.store.deaths_since(identity, at - LOOP_WINDOW) >= LOOP_DEATHS and not start_error
        if verdict is None:
            if not (loop and facts["exit_code"] == 0 and not facts["signals"]
                    and (host.get("RestartPolicy") or {}).get("Name") in ("always", "unless-stopped")):
                return
            verdict = rules.Verdict(
                "finishes-at-once", "It finishes, and Docker keeps starting it again", "high", rules.CERTAIN,
                ["It exits with code 0, which means success.", "Its restart policy starts it again every time."],
                ["If it is a one-off job, use `restart: \"no\"` or `on-failure`.",
                 "If it should keep running, its main program must stay in the foreground."])
        self._open(cid, info, name, labels, image, verdict, (logs, note), samples, at,
                   exit_code=facts["exit_code"], loop=loop)

    def _open(self, cid, info, name, labels, image, verdict, logs, samples, at, exit_code=None, loop=False) -> None:
        identity, shown, project = identity_of(labels, name)
        lines, note = logs
        if info:
            self.store.save_setup(identity, self._setup(info), at)
        host = info.get("HostConfig") or {}
        evidence = {
            "verdict": verdict.dict(),
            "exit_code": exit_code,
            "restart_policy": (host.get("RestartPolicy") or {}).get("Name") or "no",
            "restarts": info.get("RestartCount", 0),
            "started_at": parse_time((info.get("State") or {}).get("StartedAt")),
            "memory_limit": host.get("Memory") or 0,
            "samples": [s for s in samples if s[0] <= at + 1],
            "logs": lines, "log_note": note,
            "changes": self._changes(identity, at),
            "related": self.store.related(project, identity, at),
            "container": name,
        }
        case, news = self.store.report(identity=identity, container_id=cid[:12], name=shown, project=project,
                                       image=image, verdict=verdict.dict(), evidence=evidence, at=at, loop=loop)
        if news:
            print(f"[case {case['id']}] {shown}: {verdict.title} ({news})")
            # Old deaths found after a start are filed, but nobody is woken for them.
            if verdict.severity != "low" and time.time() - at < 600:
                alerts.send(self.settings, case, "looping" if loop else news)

    def _settled_logs(self, cid: str, started: float, ended: float) -> tuple[list[str], str]:
        lines, note = self._logs(cid, started, ended)
        give_up = time.monotonic() + PATIENCE
        while note == OFFLINE and time.monotonic() < give_up and not self.stopping.wait(1):
            lines, note = self._logs(cid, started, ended)
        for pause in LOG_RETRIES:
            if lines or note != SILENT or time.time() - ended > 10:
                break
            time.sleep(pause)
            later, later_note = self._logs(cid, started, ended)
            if later:
                lines, note = later, later_note
        return lines, note

    def _logs(self, cid: str, started: float, ended: float) -> tuple[list[str], str]:
        try:
            # A quick restart may already be writing the next log, so ask for this run only.
            window = {"since": max(started - 1, 1.0)} if started else {}
            if ended:
                window["until"] = ended + 1
            raw = (self.client or self.connect()).api.logs(
                cid, tail=self.settings.log_lines, timestamps=True, **window)
        except NotFound:
            return [], f"{REMOVED} before its log could be read."
        except APIError as exc:  # Docker answered, but refused (first: it is also a RequestException)
            if exc.response is not None and exc.response.status_code in (502, 503, 504):
                return [], OFFLINE  # the proxy answered, Docker behind it did not
            return [], f"Docker could not read the log: {exc.explanation or type(exc).__name__}"
        except (requests.RequestException, OSError, DockerException):
            return [], OFFLINE
        lines = []
        for line in raw.decode("utf-8", "replace").splitlines():
            stamp, _, text = line.partition(" ")
            try:
                at = parse_time(stamp)
            except ValueError:
                at, text = 0, line
            if at and ((started and at < started - 0.01) or (ended and at > ended + 0.1)):
                continue  # from an earlier or later run (Docker waits 0.1 s before a restart)
            text = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", text)[:2000]
            lines.append(f"{at:.3f} {rules.hide_secrets(text)}")
        return lines, "" if lines else SILENT

    def _neighbours(self, labels: dict, own_name: str) -> dict[str, str]:
        project = labels.get("com.docker.compose.project", "")
        found = {}
        try:
            others = (self.client or self.connect()).api.containers(all=True)
        except Exception:  # only a hint: never lose a case over it
            return found
        for other in others:
            name = (other.get("Names") or [""])[0].lstrip("/")
            _, shown, its_project = identity_of(other.get("Labels") or {}, name)
            if name != own_name and its_project == project:
                found[shown] = found[name] = other["State"]
        return found

    # --- what changed ----------------------------------------------------------
    def _remember_setup(self, cid: str, at: float) -> None:
        info = self._inspect(cid)
        if info:
            identity = identity_of(info["Config"].get("Labels") or {}, info["Name"].lstrip("/"))[0]
            self.store.save_setup(identity, self._setup(info), at)

    def _setup(self, info: dict) -> dict:
        config, host = info.get("Config") or {}, info.get("HostConfig") or {}
        environment = {}
        for entry in config.get("Env") or []:
            key, _, value = entry.partition("=")
            # Keep a keyed fingerprint, never the value: enough to see that it changed.
            environment[key] = hmac.new(self.settings.key.encode(), value.encode(), "sha256").hexdigest()[:16]
        command = " ".join((config.get("Entrypoint") or []) + (config.get("Cmd") or []))
        ports = host.get("PortBindings") or {}
        return {
            "image": config.get("Image", ""), "image_id": info.get("Image", ""),
            "command": rules.hide_secrets(command)[:500], "env": environment,
            "memory_limit": host.get("Memory") or 0, "cpus": (host.get("NanoCpus") or 0) / 1e9,
            "mounts": sorted(f"{m.get('Source') or m.get('Name')}:{m.get('Destination')}" for m in info.get("Mounts") or []),
            "ports": sorted(f"{b.get('HostPort')}:{inside}" for inside, binds in ports.items() for b in binds or []),
        }

    def _changes(self, identity: str, at: float) -> dict | None:
        setups = self.store.last_two_setups(identity)
        if len(setups) < 2 or at - setups[0]["at"] > CATCH_UP:
            return None
        return {"at": setups[0]["at"], "items": describe_changes(setups[1]["config"], setups[0]["config"])}


def describe_changes(old: dict, new: dict) -> list[str]:
    out = []
    if old["image"] != new["image"]:
        out.append(f"Image changed from {old['image']} to {new['image']}")
    elif old["image_id"] != new["image_id"]:
        out.append(f"{new['image']} was rebuilt or updated (same name, new content)")
    if old["command"] != new["command"]:
        out.append(f"Start command changed from `{old['command']}` to `{new['command']}`")
    for key in sorted(set(old["env"]) | set(new["env"])):
        if key not in new["env"]:
            out.append(f"Variable {key} was removed")
        elif key not in old["env"]:
            out.append(f"Variable {key} was added")
        elif old["env"][key] != new["env"][key]:
            out.append(f"Variable {key} has a new value")
    if old["memory_limit"] != new["memory_limit"]:
        words = [rules.mb(v) if v else "none" for v in (old["memory_limit"], new["memory_limit"])]
        out.append(f"Memory limit changed from {words[0]} to {words[1]}")
    if old["cpus"] != new["cpus"]:
        out.append(f"CPU limit changed from {old['cpus'] or 'none'} to {new['cpus'] or 'none'}")
    for field, word in (("mounts", "Mount"), ("ports", "Port")):
        out += [f"{word} {v} was removed" for v in old[field] if v not in new[field]]
        out += [f"{word} {v} was added" for v in new[field] if v not in old[field]]
    return out
