"""The website. A report runs in the background while the page asks how it is going, about once a second.

Nothing about visitors is kept: a finished report stays in memory for 10 minutes so the page can fetch it, then it is
gone. If the page stops asking for 30 seconds, the work stops.
"""
import logging
import os
import secrets
import threading
import time
from collections import defaultdict, deque
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.datastructures import Headers, MutableHeaders
from starlette.exceptions import HTTPException

from . import __version__
from .cache import Cache
from .chain import SERVERS, Chain, ChainError
from .gecko import Gecko, GeckoError
from .report import Dates, Period, ReportError, Stopped, build, check_wallet, times

STATIC = Path(__file__).parent / 'static'
KEEP = 600        # seconds a finished report stays in memory
GONE = 30         # seconds without a question from the page before the work stops
MAX_BODY = 2048
POLICY = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; "
          "frame-ancestors 'none'; form-action 'self'; base-uri 'none'; object-src 'none'")
HEADERS = {'Content-Security-Policy': POLICY, 'X-Content-Type-Options': 'nosniff', 'Referrer-Policy': 'no-referrer',
           'X-Frame-Options': 'DENY', 'Permissions-Policy': 'camera=(), microphone=(), geolocation=(), payment=()'}
log = logging.getLogger('swapcost')


@dataclass
class Settings:
    key: str
    servers: list[tuple[str, float]] = field(default_factory=lambda: list(SERVERS))
    cache: str = 'var/cache.sqlite3'
    starts_per_minute: int = 6
    jobs_at_once: int = 2
    trust_proxy: bool = False  # only behind your own proxy that always replaces X-Real-IP

    @classmethod
    def from_env(cls) -> 'Settings':
        env = os.environ
        servers = []
        for item in env.get('SOLANA_RPC_URLS', '').split(','):  # "url requests_per_second, url ..."
            url, _, speed = item.strip().partition(' ')
            if url:
                servers.append((url, float(speed.strip() or 2)))
        return cls(key=env.get('COINGECKO_API_KEY', '').strip(), servers=servers or list(SERVERS),
                   cache=env.get('SWAPCOST_CACHE', 'var/cache.sqlite3'),
                   starts_per_minute=int(env.get('SWAPCOST_STARTS_PER_MINUTE', '6')),
                   jobs_at_once=int(env.get('SWAPCOST_JOBS_AT_ONCE', '2')),
                   trust_proxy=env.get('SWAPCOST_TRUST_PROXY', '').lower() in {'1', 'true', 'yes'})


def load_env(path: Path = Path('.env')) -> None:
    """Read KEY=value lines into the environment, without replacing anything already set."""
    if path.exists():
        for line in path.read_text(encoding='utf-8').splitlines():
            name, sign, value = line.strip().partition('=')
            if sign and name and not name.startswith('#'):
                os.environ.setdefault(name.strip(), value.strip().strip('"\''))


class Busy(Exception):
    pass


@dataclass
class Job:
    wallet: str
    period: Period
    asked: float
    state: str = 'working'
    step: str = 'trades'
    done: int = 0
    total: int = 0
    result: dict[str, Any] | None = None
    error: str = ''
    finished: float = 0.0


class Jobs:
    def __init__(self, run: Callable[[str, Period, Callable[[str, int, int], None]], dict[str, Any]], at_once: int,
                 clock: Callable[[], float] = time.monotonic):
        self.run, self.clock = run, clock
        self._jobs: dict[str, Job] = {}
        self._lock = threading.Lock()
        self._slots = threading.BoundedSemaphore(at_once)

    def _tidy(self) -> None:
        now = self.clock()
        with self._lock:
            for name in [n for n, j in self._jobs.items() if j.state != 'working' and now - j.finished > KEEP]:
                del self._jobs[name]

    def start(self, wallet: str, period: Period) -> str:
        self._tidy()
        if not self._slots.acquire(blocking=False):
            raise Busy
        name = secrets.token_urlsafe(18)
        job = Job(wallet, period, self.clock())
        with self._lock:
            self._jobs[name] = job
        try:
            threading.Thread(target=self._work, args=(job,), daemon=True).start()
        except RuntimeError:  # pragma: no cover - the computer has run out of threads
            self._slots.release()
            raise Busy from None
        return name

    def _work(self, job: Job) -> None:
        def progress(step: str, done: int, total: int) -> None:
            if self.clock() - job.asked > GONE:
                raise Stopped
            job.step, job.done, job.total = step, done, total

        try:
            job.result, job.state = self.run(job.wallet, job.period, progress), 'done'
        except Stopped:
            job.state, job.error = 'stopped', 'The report stopped because the page was closed.'
        except (ReportError, GeckoError, ChainError) as exc:
            job.state, job.error = 'failed', str(exc)
        except Exception:
            log.exception('a report failed')
            job.state, job.error = 'failed', 'Something went wrong on our side. Please try again.'
        finally:
            job.finished = self.clock()
            self._slots.release()

    def look(self, name: str) -> dict[str, Any] | None:
        self._tidy()
        with self._lock:
            job = self._jobs.get(name)
        if job is None:
            return None
        job.asked = self.clock()
        answer: dict[str, Any] = {'state': job.state, 'step': job.step, 'done': job.done, 'total': job.total}
        if job.state == 'done':
            answer['report'] = job.result
        elif job.state != 'working':
            answer['error'] = job.error
        return answer


class Limiter:
    def __init__(self, per_minute: int, clock: Callable[[], float] = time.monotonic):
        self.per_minute, self.clock = per_minute, clock
        self._seen: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def allow(self, who: str) -> bool:
        now = self.clock()
        with self._lock:
            if len(self._seen) > 5000:
                self._seen = defaultdict(deque, {k: v for k, v in self._seen.items() if v and v[-1] > now - 60})
            times = self._seen[who]
            while times and times[0] <= now - 60:
                times.popleft()
            if len(times) >= self.per_minute:
                return False
            times.append(now)
            return True


class Shield:
    """Plain ASGI: limits the size of what is sent to us, limits new reports per visitor, adds security headers."""

    def __init__(self, app: Any, limiter: Limiter, trust_proxy: bool):
        self.app, self.limiter, self.trust_proxy = app, limiter, trust_proxy

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope['type'] != 'http':
            return await self.app(scope, receive, send)
        path = scope['path']

        async def send_with_headers(message: dict[str, Any]) -> None:
            if message['type'] == 'http.response.start':
                headers = MutableHeaders(scope=message)
                headers.update(HEADERS)
                headers['Cache-Control'] = 'no-store' if path.startswith('/api/') else 'no-cache'
            await send(message)

        async def refuse(status: int, text: str) -> None:
            await JSONResponse({'error': text}, status)(scope, receive, send_with_headers)

        size = Headers(scope=scope).get('content-length', '0')
        if not size.isdigit() or int(size) > MAX_BODY:
            return await refuse(413, 'That request is too big.')
        if scope['method'] == 'POST':
            who = scope['client'][0] if scope.get('client') else 'unknown'
            if self.trust_proxy:
                who = Headers(scope=scope).get('x-real-ip', who)
            if not self.limiter.allow(who):
                return await refuse(429, 'Too many reports. Please wait a minute.')
        received = 0

        async def receive_limited() -> dict[str, Any]:
            nonlocal received
            message = await receive()
            received += len(message.get('body', b''))
            if received > MAX_BODY:
                raise HTTPException(413)
            return message

        return await self.app(scope, receive_limited, send_with_headers)


class Ask(BaseModel):
    """Either `days`, or both dates. Dates are written as 2026-12-31, and both days are included."""
    wallet: str = Field(max_length=60)
    days: int | None = None
    first: str | None = Field(default=None, max_length=10)
    last: str | None = Field(default=None, max_length=10)

    def period(self) -> Period:
        if self.days is not None and self.first is None and self.last is None:
            return self.days
        if self.days is None and self.first is not None and self.last is not None:
            return Dates(self.first, self.last)
        raise ReportError('Please paste a Solana wallet address and choose a period.')


def create_app(settings: Settings | None = None, run: Callable[..., dict[str, Any]] | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    if run is None:
        cache = Cache(settings.cache)
        gecko, chain = Gecko(settings.key, cache), Chain(settings.servers, cache)

        def run(wallet: str, period: Period, progress: Callable[[str, int, int], None]) -> dict[str, Any]:
            return build(gecko, chain, wallet, period, progress=progress)

        @asynccontextmanager
        async def lifespan(_app: FastAPI):  # type: ignore[no-untyped-def]
            cache.prune()
            yield
    else:
        lifespan = None
    jobs = Jobs(run, settings.jobs_at_once)
    app = FastAPI(title='Swaplytics', version=__version__, docs_url=None, redoc_url=None, openapi_url=None,
                  lifespan=lifespan)
    app.add_middleware(Shield, limiter=Limiter(settings.starts_per_minute), trust_proxy=settings.trust_proxy)

    @app.exception_handler(HTTPException)
    async def http_error(_request: Request, exc: HTTPException) -> JSONResponse:
        text = {404: 'This page does not exist.', 413: 'That request is too big.'}.get(exc.status_code,
                                                                                     'We could not read that request.')
        return JSONResponse({'error': text}, exc.status_code)

    @app.exception_handler(RequestValidationError)
    async def invalid(_request: Request, _exc: RequestValidationError) -> JSONResponse:
        return JSONResponse({'error': 'Please paste a Solana wallet address and choose a period.'}, 422)

    @app.get('/api/health')
    def health() -> dict[str, bool]:
        return {'ok': True}

    @app.post('/api/reports')
    def start(ask: Ask) -> JSONResponse:
        try:
            wallet, period = check_wallet(ask.wallet), ask.period()
            times(period, time.time())  # dates that cannot be used are refused before any work
        except ReportError as exc:
            return JSONResponse({'error': str(exc)}, 422)
        try:
            name = jobs.start(wallet, period)
        except Busy:
            return JSONResponse({'error': 'We are making other reports right now. Please try again in a minute.'}, 503)
        return JSONResponse({'id': name}, 202)

    @app.get('/api/reports/{name}')
    def look(name: str) -> JSONResponse:
        answer = jobs.look(name) if len(name) <= 40 else None
        if answer is None:
            return JSONResponse({'error': 'This report has expired. Please start a new one.'}, 404)
        return JSONResponse(answer)

    def page(name: str) -> Callable[[], FileResponse]:
        return lambda: FileResponse(STATIC / name)

    app.get('/', include_in_schema=False)(page('index.html'))
    app.get('/how', include_in_schema=False)(page('how.html'))
    app.mount('/static', StaticFiles(directory=STATIC), name='static')
    return app


def main() -> None:
    load_env()
    settings = Settings.from_env()
    if not settings.key:
        raise SystemExit('Save a CoinGecko API key in .env first (see README).')
    host, port = os.environ.get('HOST', '127.0.0.1'), int(os.environ.get('PORT', '8030'))
    uvicorn.run(create_app(settings), host=host, port=port, proxy_headers=False, server_header=False)


if __name__ == '__main__':
    main()
