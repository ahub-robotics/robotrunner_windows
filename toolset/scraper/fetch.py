"""Descarga de páginas: HTTP cortés por defecto y renderizado opcional por CDP."""
from __future__ import annotations

from dataclasses import dataclass
import gzip
import hashlib
import itertools
import json
import os
import threading
import time
from collections import OrderedDict
from pathlib import Path
from urllib.parse import urlsplit

import requests

from .robots import RobotsRules

DEFAULT_USER_AGENT = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36 RPA-Agent-Scraper/1.0")


class FetchError(RuntimeError):
    def __init__(self, url: str, message: str, status: int | None = None):
        super().__init__(f"{url}: {message}")
        self.url, self.status = url, status


@dataclass
class Page:
    url: str
    final_url: str
    status: int
    html: str
    elapsed: float
    mode: str
    from_cache: bool = False


def _check_url(url: str) -> str:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise FetchError(url, "solo se admiten URLs http(s) absolutas")
    return url


class Fetcher:
    """Respeta robots.txt, espacia peticiones por dominio, reintenta y cachea."""

    def __init__(self, *, user_agent: str = DEFAULT_USER_AGENT, timeout: float = 30.0,
                 delay_seconds: float = 0.3, max_retries: int = 2, respect_robots: bool = True,
                 cache_size: int = 64, cdp: str | None = None, session: requests.Session | None = None,
                 page_cache_dir: str | os.PathLike | None = None, page_cache_ttl: float = 2 * 3600):
        self.user_agent, self.timeout, self.delay = user_agent, timeout, delay_seconds
        self.max_retries, self.respect_robots = max_retries, respect_robots
        self.cdp = cdp
        self.session = session or requests.Session()
        self.session.headers.update({"User-Agent": user_agent,
                                     "Accept-Language": "es-ES,es;q=0.9,en;q=0.8"})
        self._cache: OrderedDict[tuple, Page] = OrderedDict()
        self._cache_size = cache_size
        # Páginas renderizadas guardadas en disco unas horas: corregir una receta y volver a pasarla
        # por las mismas URLs no obliga a cargar otra vez cientos de páginas en el navegador.
        self._page_cache_dir = Path(page_cache_dir) if page_cache_dir else None
        self._page_cache_ttl = page_cache_ttl
        self._robots: dict[str, RobotsRules | None] = {}
        self._last: dict[str, float] = {}
        self._lock = threading.Lock()
        self._host_locks: dict[str, threading.Lock] = {}

    # -- cortesía -----------------------------------------------------------
    def _host_lock(self, host: str) -> threading.Lock:
        with self._lock:
            return self._host_locks.setdefault(host, threading.Lock())

    def _wait_turn(self, host: str, delay_seconds: float | None = None) -> None:
        delay = max(self.delay, delay_seconds or 0.0)
        with self._host_lock(host):
            wait = self._last.get(host, 0.0) + delay - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last[host] = time.monotonic()

    def allowed(self, url: str) -> bool:
        if not self.respect_robots:
            return True
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        if origin not in self._robots:
            try:
                response = self.session.get(origin + "/robots.txt", timeout=min(self.timeout, 10))
                parser = None if response.status_code >= 400 else RobotsRules(response.text)
            except requests.RequestException:
                parser = None
            self._robots[origin] = parser
        parser = self._robots[origin]
        return True if parser is None else parser.can_fetch(self.user_agent, url)

    # -- caché ----------------------------------------------------------------
    def _cached(self, key):
        with self._lock:
            page = self._cache.get(key)
            if page is not None:
                self._cache.move_to_end(key)
            return page

    def _remember(self, key, page: Page) -> None:
        with self._lock:
            self._cache[key] = page
            self._cache.move_to_end(key)
            while len(self._cache) > self._cache_size:
                self._cache.popitem(last=False)

    # -- descarga -------------------------------------------------------------
    def get(self, url: str, *, mode: str = "http", use_cache: bool = True, wait_selector: str | None = None,
            scroll: bool = False, max_scrolls: int = 40, wait_condition: str | None = None,
            delay_seconds: float | None = None) -> Page:
        """wait_condition: expresión JS booleana que sustituye a wait_selector (p. ej. 'tabla o aviso')."""
        _check_url(url)
        key = (url, mode, wait_selector, scroll, wait_condition)
        if use_cache and (page := self._cached(key)) is not None:
            return Page(**{**page.__dict__, "from_cache": True})
        if use_cache and mode == "browser" and (page := self._disk_page(url)) is not None:
            self._remember(key, page)
            return page
        if not self.allowed(url):
            raise FetchError(url, "robots.txt no permite descargar esta URL")
        self._wait_turn(urlsplit(url).hostname or "", delay_seconds)
        if mode == "browser":
            page = self._render(url, wait_selector=wait_selector, scroll=scroll, max_scrolls=max_scrolls,
                                wait_condition=wait_condition)
        else:
            page = self._http(url)
        self._remember(key, page)
        if mode == "browser":
            self._store_page(page)
        return page

    # Una página muy corta suele ser un aviso, un bloqueo o una carga incompleta: no se guarda.
    _MIN_STORED_CHARS = 30000

    def _disk_path(self, url: str) -> Path | None:
        if self._page_cache_dir is None:
            return None
        return self._page_cache_dir / (hashlib.sha256(url.encode("utf-8")).hexdigest() + ".json.gz")

    def _disk_page(self, url: str) -> Page | None:
        path = self._disk_path(url)
        try:
            if path is None or time.time() - path.stat().st_mtime > self._page_cache_ttl:
                return None
            data = json.loads(gzip.decompress(path.read_bytes()).decode("utf-8"))
            return Page(**{**data, "from_cache": True})
        except (OSError, ValueError, TypeError):
            return None

    def forget(self, url: str) -> None:
        """Borra la copia en caché de una URL (p. ej. si resultó ser una página de error)."""
        path = self._disk_path(url)
        try:
            if path is not None:
                path.unlink(missing_ok=True)
        except OSError:
            pass
        with self._lock:
            for key in [key for key in self._cache if isinstance(key, tuple) and url in key]:
                self._cache.pop(key, None)

    def _store_page(self, page: Page) -> None:
        path = self._disk_path(page.url)
        if path is None or len(page.html) < self._MIN_STORED_CHARS:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix(".tmp")
            temporary.write_bytes(gzip.compress(json.dumps({**page.__dict__, "from_cache": False}).encode("utf-8")))
            os.replace(temporary, path)
        except OSError:
            pass

    def _http(self, url: str) -> Page:
        last_error = None
        for attempt in range(self.max_retries + 1):
            started = time.monotonic()
            try:
                response = self.session.get(url, timeout=self.timeout)
            except requests.RequestException as exc:
                last_error = FetchError(url, f"error de red: {type(exc).__name__}: {exc}")
            else:
                if response.status_code in (429, 500, 502, 503, 504):
                    last_error = FetchError(url, f"HTTP {response.status_code}", response.status_code)
                elif response.status_code >= 400:
                    raise FetchError(url, f"HTTP {response.status_code}", response.status_code)
                else:
                    content_type = response.headers.get("Content-Type", "")
                    if content_type and "html" not in content_type and "xml" not in content_type:
                        raise FetchError(url, f"el contenido no es HTML ({content_type})", response.status_code)
                    if response.encoding is None or response.encoding.lower() == "iso-8859-1":
                        response.encoding = response.apparent_encoding or "utf-8"
                    return Page(url, response.url, response.status_code, response.text,
                                round(time.monotonic() - started, 3), "http")
            if attempt < self.max_retries:
                time.sleep(min(8.0, 1.0 * 2 ** attempt))
        raise last_error

    def _render(self, url: str, **options) -> Page:
        target = self.cdp or os.environ.get("AGENT_BROWSER_CDP") or os.environ.get("RPA_SCRAPER_CDP")
        if not target:
            raise FetchError(url, "el modo browser necesita configurable.scraper.cdp (puerto o URL CDP)")
        from toolset.browser.chrome_launcher import ChromeLaunchError, autolaunch_enabled, ensure_chrome_cdp
        if autolaunch_enabled():
            # Igual que el agente browser: si el Chrome del robot está cerrado, se abre con su perfil.
            try:
                ensure_chrome_cdp(str(target))
            except ChromeLaunchError as exc:
                raise FetchError(url, f"no se pudo abrir el Chrome del robot: {exc}") from None
        return CdpRenderer(target, timeout=self.timeout).render(url, **options)

    def close(self) -> None:
        self.session.close()


class CdpRenderer:
    """Abre una pestaña propia en segundo plano, lee el DOM renderizado y la cierra.

    No toca las pestañas existentes del navegador.
    """

    def __init__(self, target: str, timeout: float = 30.0):
        self.target, self.timeout = str(target).strip(), timeout
        self._ids = itertools.count(1)

    def _endpoint(self) -> str:
        if self.target.startswith("ws://") or self.target.startswith("wss://"):
            return self.target
        base = self.target if "://" in self.target else f"http://127.0.0.1:{self.target}"
        response = requests.get(base.rstrip("/") + "/json/version", timeout=5)
        response.raise_for_status()
        return response.json()["webSocketDebuggerUrl"]

    def _call(self, socket, method, params=None, session=None, deadline=None):
        identifier = next(self._ids)
        message = {"id": identifier, "method": method, "params": params or {}}
        if session:
            message["sessionId"] = session
        socket.send(json.dumps(message))
        while True:
            remaining = (deadline or time.monotonic() + self.timeout) - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"CDP {method} sin respuesta")
            data = json.loads(socket.recv(timeout=remaining))
            if data.get("id") == identifier:
                if "error" in data:
                    raise RuntimeError(f"CDP {method}: {data['error'].get('message')}")
                return data.get("result", {})

    def _eval(self, socket, session, expression, deadline):
        result = self._call(socket, "Runtime.evaluate", {"expression": expression, "returnByValue": True,
                                                         "awaitPromise": True}, session, deadline)
        return result.get("result", {}).get("value")

    def render(self, url: str, *, wait_selector=None, scroll=False, max_scrolls=40, wait_condition=None) -> Page:
        from websockets.sync.client import connect

        started = time.monotonic()
        deadline = started + self.timeout + (max_scrolls * 1.5 if scroll else 0)
        with connect(self._endpoint(), max_size=64 * 1024 * 1024, open_timeout=10) as socket:
            target_id = self._call(socket, "Target.createTarget",
                                   {"url": "about:blank", "background": True}, deadline=deadline)["targetId"]
            try:
                session = self._call(socket, "Target.attachToTarget", {"targetId": target_id, "flatten": True},
                                     deadline=deadline)["sessionId"]
                self._call(socket, "Page.navigate", {"url": url}, session, deadline)
                self._wait(socket, session, "document.readyState === 'complete'", deadline)
                self._settle_interstitial(socket, session, deadline)
                if wait_condition:
                    self._wait(socket, session, wait_condition, deadline)
                elif wait_selector:
                    self._wait(socket, session, f"!!document.querySelector({json.dumps(wait_selector)})", deadline)
                if scroll:
                    self._scroll(socket, session, max_scrolls, deadline)
                document = self._eval(socket, session, "document.documentElement.outerHTML", deadline)
                final_url = self._eval(socket, session, "location.href", deadline) or url
            finally:
                try:
                    self._call(socket, "Target.closeTarget", {"targetId": target_id},
                               deadline=time.monotonic() + 5)
                except Exception:
                    pass
        if not document:
            raise FetchError(url, "el navegador no devolvió HTML")
        return Page(url, final_url, 200, document, round(time.monotonic() - started, 3), "browser")

    # Página casi vacía: puede ser una pantalla intermedia que el propio navegador completa y recarga
    # sola (redirecciones con JS, comprobación automática del sitio). No se interactúa con ella: solo
    # se espera, como una persona, a que el navegador llegue a la página final. Si no pasa sola, se
    # lee tal cual y la detección de bloqueo del scraper la marca y detiene la pasada.
    _THIN_PAGE = "(document.body ? document.body.innerText.trim().length : 0) < 400"
    INTERSTITIAL_GRACE = 12.0

    def _settle_interstitial(self, socket, session, deadline):
        limit = min(deadline, time.monotonic() + self.INTERSTITIAL_GRACE)
        while time.monotonic() < limit and self._eval(socket, session, self._THIN_PAGE, deadline):
            self._eval(socket, session, "window.__rpaMark = 1", deadline)
            while time.monotonic() < limit:
                time.sleep(0.5)
                try:
                    if not self._eval(socket, session, "window.__rpaMark === 1", deadline):
                        break  # el documento cambió: el navegador ha navegado solo
                except RuntimeError:
                    break  # contexto destruido durante la navegación
            else:
                return
            try:
                self._wait(socket, session, "document.readyState === 'complete'", deadline)
            except RuntimeError:
                continue

    def _wait(self, socket, session, condition, deadline):
        while time.monotonic() < deadline:
            if self._eval(socket, session, f"Boolean({condition})", deadline):
                return
            time.sleep(0.25)
        raise TimeoutError(f"No se cumplió {condition!r} a tiempo")

    def _scroll(self, socket, session, max_scrolls, deadline):
        stable = 0
        previous = None
        for _ in range(max_scrolls):
            if time.monotonic() >= deadline:
                break
            height = self._eval(socket, session,
                                "window.scrollTo(0, document.body.scrollHeight); document.body.scrollHeight",
                                deadline)
            time.sleep(1.0)
            current = self._eval(socket, session, "document.body.scrollHeight", deadline)
            if current == previous == height:
                stable += 1
                if stable >= 2:
                    return
            else:
                stable = 0
            previous = current
