import hashlib
import hmac
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .config import Settings
from .store import Store
from .watcher import Watcher

STATIC = Path(__file__).parent / "static"
COOKIE, SESSION_DAYS = "dd_session", 30


class Login(BaseModel):
    password: str = Field(max_length=500)


class Sessions:
    """Signed cookies. Changing the password signs everyone out."""

    def __init__(self, settings: Settings) -> None:
        self.password = settings.password.encode()
        self.key = hashlib.sha256(settings.key.encode() + b"|" + self.password).digest()
        self.failures: list[float] = []
        self.lock = threading.Lock()

    def _sign(self, expires: str) -> str:
        return hmac.new(self.key, expires.encode(), "sha256").hexdigest()

    def new(self) -> str:
        expires = str(int(time.time()) + SESSION_DAYS * 86400)
        return f"{expires}.{self._sign(expires)}"

    def valid(self, token: str) -> bool:
        expires, _, signature = token.partition(".")
        return (expires.isascii() and expires.isdigit() and signature.isascii()
                and hmac.compare_digest(signature, self._sign(expires)) and int(expires) > time.time())

    def check(self, password: str) -> bool:
        with self.lock:
            now = time.time()
            self.failures = [t for t in self.failures if now - t < 60]
            if len(self.failures) >= 10:
                raise HTTPException(429, "Too many wrong passwords. Wait a minute, then try again.")
            if hmac.compare_digest(password.encode(), self.password):
                return True
            self.failures.append(now)
            return False


def report_text(case: dict) -> str:
    """The case as plain Markdown, to paste into a ticket or a chat."""
    evidence, verdict = case["evidence"], case["evidence"]["verdict"]

    def when(value: float) -> str:
        return datetime.fromtimestamp(value, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

    lines = [f"# {case['name']}: {case['title']}", "",
             f"- Container: {evidence['container']} ({case['image']})", f"- First seen: {when(case['first_at'])}"]
    if case["count"] > 1:
        lines.append(f"- Happened {case['count']} times, last at {when(case['last_at'])}")
    lines += [f"- Confidence: {case['confidence']}", "", "## Evidence", ""] + [f"- {b}" for b in verdict["because"]]
    if evidence["changes"]:
        lines += ["", f"## Changed at {when(evidence['changes']['at'])}", ""]
        lines += [f"- {c}" for c in evidence["changes"]["items"]]
    lines += ["", "## What to try", ""] + [f"- {f}" for f in verdict["fix"]]
    if evidence["logs"]:
        lines += ["", "## Last log lines", "", "```"]
        lines += [line.partition(" ")[2] for line in evidence["logs"][-40:]] + ["```"]
    return "\n".join(lines) + "\n"


def create_app(settings: Settings | None = None, watcher: Watcher | None = None, store: Store | None = None) -> FastAPI:
    settings = settings or Settings()
    store = store or Store(settings.data_dir / "detective.db")
    watcher = watcher or Watcher(settings, store)
    sessions = Sessions(settings)

    @asynccontextmanager
    async def lifespan(_app):
        watcher.start()
        yield
        watcher.stop()

    app = FastAPI(title="Docker Detective", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def headers(request: Request, call_next):
        response = await call_next(request)
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'")
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers.setdefault("Cache-Control", "no-store" if request.url.path.startswith("/api") else "no-cache")
        return response

    def signed_in(request: Request) -> None:
        if not sessions.valid(request.cookies.get(COOKIE, "")):
            raise HTTPException(401, "Sign in first.")

    guard = [Depends(signed_in)]

    @app.post("/api/login")
    def login(body: Login, request: Request, response: Response):
        if not sessions.check(body.password):
            raise HTTPException(401, "That password is not right.")
        secure = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
        response.set_cookie(COOKIE, sessions.new(), max_age=SESSION_DAYS * 86400,
                            httponly=True, samesite="strict", secure=secure)
        return {"ok": True}

    @app.post("/api/logout")
    def logout(response: Response):
        response.delete_cookie(COOKIE)
        return {"ok": True}

    @app.get("/api/overview", dependencies=guard)
    def overview():
        return {"connected": watcher.connected, "problem": watcher.problem,
                "containers": watcher.containers, "cases": store.cases()}

    @app.get("/api/cases/{case_id}", dependencies=guard)
    def case(case_id: int):
        found = store.case(case_id)
        if not found:
            raise HTTPException(404, "This case no longer exists.")
        return found

    @app.get("/api/cases/{case_id}/report", dependencies=guard, response_class=PlainTextResponse)
    def report(case_id: int):
        return report_text(case(case_id))

    @app.post("/api/cases/{case_id}/close", dependencies=guard)
    def close(case_id: int):
        case(case_id)
        store.finish(case_id, "closed")
        return {"ok": True}

    @app.get("/healthz")
    def health():
        return JSONResponse({"docker": watcher.connected}, status_code=200 if watcher.connected else 503)

    @app.get("/")
    def index():
        return FileResponse(STATIC / "index.html")

    app.mount("/", StaticFiles(directory=STATIC), name="static")
    return app
