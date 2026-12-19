"""Política de seguridad del agente de reconocimiento (ReconAgent).

El reconocimiento observa antes de planificar. Puede navegar, hacer clic en
controles de lectura (paginación, pestañas, desplegables, enlaces, descargas),
rellenar campos sin enviarlos y descargar información a su sandbox. No puede
enviar formularios, iniciar procesos, comprar, borrar ni subir archivos.

Las acciones sensibles pero legítimas (iniciar sesión, controles ambiguos,
navegar fuera de los dominios de la petición, aceptar diálogos) requieren un
permiso: configurado de antemano en ``configurable.recon.permissions`` o
concedido por el usuario en la consola.

Todo se decide aquí, en código, no en el prompt. La clasificación de un control
es deliberadamente conservadora: ante la duda, un clic se trata como ``unknown``
y exige permiso.
"""
from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
import unicodedata
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit


# ---------------------------------------------------------------------------
# Categorías
# ---------------------------------------------------------------------------

SAFE = "safe"
# Concedibles mediante permiso (configuración o consola).
LOGIN = "login"
UNKNOWN = "unknown"
EXTERNAL_NAVIGATION = "external_navigation"
DIALOG_ACCEPT = "dialog_accept"
GRANTABLE = frozenset({LOGIN, UNKNOWN, EXTERNAL_NAVIGATION, DIALOG_ACCEPT})
# Nunca concedibles: cambian estado o tienen efectos permanentes.
SUBMIT = "submit"
STARTS_PROCESS = "starts_process"
PURCHASE = "purchase"
DESTRUCTIVE = "destructive"
UPLOAD = "upload"
FORBIDDEN = frozenset({SUBMIT, STARTS_PROCESS, PURCHASE, DESTRUCTIVE, UPLOAD})

CATEGORY_LABELS = {
    LOGIN: "iniciar sesión",
    UNKNOWN: "control de efecto desconocido",
    EXTERNAL_NAVIGATION: "navegar fuera de los dominios de la petición",
    DIALOG_ACCEPT: "aceptar un diálogo del navegador",
    SUBMIT: "enviar datos",
    STARTS_PROCESS: "iniciar un proceso",
    PURCHASE: "comprar o contratar",
    DESTRUCTIVE: "borrar o cerrar sesión",
    UPLOAD: "subir archivos",
}

QUESTION_MODES = ("assume", "ask")


def _plain(value: Any) -> str:
    """Minúsculas sin acentos para comparar etiquetas en varios idiomas."""
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = "".join(char for char in text if not unicodedata.combining(char))
    return re.sub(r"\s+", " ", text.replace("_", " ").replace("-", " ")).strip().lower()


def _rx(pattern: str) -> re.Pattern:
    return re.compile(pattern, re.IGNORECASE)


# El orden importa: se evalúan de arriba abajo y gana la primera coincidencia.
_DENY_PATTERNS: tuple[tuple[str, re.Pattern], ...] = (
    (DESTRUCTIVE, _rx(r"\b(delete|remove|borrar|eliminar|suprimir|log ?out|sign ?out|cerrar sesion|"
                      r"desactivar|deactivate|darse de baja|unsubscribe|"
                      r"cancel(ar)? (la |mi )?(cuenta|suscripcion|pedido|reserva|order|subscription|account))\b")),
    (PURCHASE, _rx(r"\b(buy|comprar|compra ya|pay|pagar|pago|checkout|order now|place order|"
                   r"realizar pedido|tramitar pedido|finalizar compra|reservar|book now|"
                   r"add to (cart|basket|bag)|anadir (al|a la) (carrito|cesta)|subscribe|suscribirse|"
                   r"suscribete|donate|donar|contratar)\b")),
    (LOGIN, _rx(r"\b(log ?in|sign ?in|iniciar sesion|inicia sesion|identificate|acceder a (tu|mi) cuenta)\b")),
    (UPLOAD, _rx(r"\b(upload|subir archivo|subir fichero|adjuntar|attach file)\b")),
    (SUBMIT, _rx(r"\b(submit|send|enviar|envia|save|guardar|confirm|confirmar|publish|publicar|"
                 r"register|registrarse|registrate|sign ?up|crear cuenta|create account|"
                 r"solicitar|finish|finalizar|terminar|vote|votar|reply|responder|comment|comentar)\b")),
    (STARTS_PROCESS, _rx(r"\b(start|begin|comenzar|empezar|iniciar|launch|lanzar|run|ejecutar|"
                         r"generate|generar|play|jugar|reset|reiniciar|restart)\b")),
)

_SEARCH = _rx(r"\b(search|buscar|busqueda|query|keyword|keywords|q|find|encontrar)\b")
_PAGINATION_TEXT = _rx(r"^(\d{1,4}|[<>«»‹›]+|next|previous|prev|siguiente|anterior|first|last|primera|"
                       r"ultima|more|mas|ver mas|load more|cargar mas|show more|mostrar mas|"
                       r"next page|previous page|pagina siguiente|pagina anterior)$")
_PAGINATION_ATTR = _rx(r"(paginat|pager|page link|page item|next|prev)")
_DISCLOSURE_ATTR = _rx(r"\b(tab|tabs|accordion|collapse|collapsible|dropdown|toggle|toggler|menu|expand|"
                       r"disclosure|details|summary|carousel|slide)\b")
_SAFE_TEXT = _rx(r"\b(ver|view|show|mostrar|details|detalles|detalle|info|informacion|more info|read more|"
                 r"leer mas|open|abrir|expand|expandir|collapse|contraer|search|buscar|filter|filtrar|"
                 r"filtros|filters|apply filters|aplicar filtros|sort|ordenar|download|descargar|export|"
                 r"exportar|print|imprimir|zoom|close|cerrar|dismiss|cancel|cancelar|no gracias|"
                 r"no thanks|skip|omitir|back|volver|atras|help|ayuda|menu|preview|vista previa)\b")
_CONSENT_TEXT = _rx(r"\b(accept|aceptar|acepto|agree|de acuerdo|reject|rechazar|ok|got it|entendido|allow|"
                    r"permitir|consent|consentir|accept all|aceptar todo|rechazar todo|personalizar)\b")
_COOKIE_CONTEXT = _rx(r"(cookie|consent|gdpr|privacy|privacidad|didomi|onetrust|cmp)")
_SAFE_ROLES = {"tab", "menuitem", "menuitemcheckbox", "menuitemradio", "treeitem", "option",
               "combobox", "columnheader", "switch", "radio", "checkbox", "listitem", "link"}
_NON_NAV_SCHEMES = ("javascript:", "mailto:", "tel:", "sms:", "data:")


@dataclass
class ElementInfo:
    """Lo observado de un control antes de interactuar con él."""

    selector: str
    text: str = ""
    role: str | None = None
    tag: str | None = None
    attributes: dict[str, str | None] = field(default_factory=dict)
    in_form: bool | None = None
    form_method: str | None = None
    form_role: str | None = None
    context: str = ""  # texto de los contenedores cercanos (banner de cookies, modal...)

    def attr(self, name: str) -> str:
        return str(self.attributes.get(name) or "")

    def label(self) -> str:
        parts = [self.text, self.attr("aria-label"), self.attr("title"), self.attr("value"),
                 self.attr("alt"), self.attr("name"), self.attr("id"), self.attr("class"),
                 self.attr("href"), self.attr("formaction"), self.attr("data-action"),
                 self.attr("onclick")]
        return _plain(" ".join(part for part in parts if part))


@dataclass(frozen=True)
class Decision:
    category: str
    reason: str

    @property
    def allowed(self) -> bool:
        return self.category == SAFE


def classify_element(info: ElementInfo) -> Decision:
    """Clasificar el efecto previsible de un clic. Conservador ante la duda."""
    label = info.label()
    for category, pattern in _DENY_PATTERNS:
        match = pattern.search(label)
        if match:
            return Decision(category, f"la etiqueta o atributos contienen {match.group(0)!r}")

    element_type = info.attr("type").lower()
    tag = (info.tag or "").lower()
    if element_type == "file":
        return Decision(UPLOAD, "es un selector de archivos")
    # Un <button> dentro de un formulario envía por defecto salvo type=button/reset.
    is_form_button = (element_type in {"submit", "image"} or bool(info.attr("formaction"))
                      or (tag == "button" and bool(info.in_form) and element_type not in {"button", "reset"}))
    if is_form_button:
        searchy = (_SEARCH.search(label) or (info.form_role or "").lower() == "search")
        if searchy and (info.form_method or "get").lower() == "get":
            return Decision(SAFE, "envía un formulario de búsqueda por GET (solo lectura)")
        return Decision(SUBMIT, "envía un formulario")

    text = _plain(info.text or info.attr("aria-label") or info.attr("title"))
    attributes = _plain(" ".join((info.attr("class"), info.attr("id"), info.attr("rel"))))
    role = (info.role or info.attr("role")).lower()
    if _PAGINATION_TEXT.match(text) or _PAGINATION_ATTR.search(attributes) or info.attr("rel") in {"next", "prev"}:
        return Decision(SAFE, "control de paginación")
    if info.attributes.get("aria-expanded") is not None or info.attr("data-toggle") or info.attr("data-bs-toggle"):
        return Decision(SAFE, "muestra u oculta contenido (aria-expanded/toggle)")
    if role in _SAFE_ROLES - {"link"} or tag in {"summary", "option", "th", "label"}:
        return Decision(SAFE, f"rol de interfaz sin efectos ({role or tag})")
    if _DISCLOSURE_ATTR.search(attributes):
        return Decision(SAFE, "pestaña, desplegable o acordeón")
    if _CONSENT_TEXT.search(text) and (_COOKIE_CONTEXT.search(_plain(info.context) + " " + label)
                                       or not info.in_form):
        return Decision(SAFE, "aviso de consentimiento o confirmación informativa fuera de formulario")
    if _SAFE_TEXT.search(text):
        return Decision(SAFE, "acción de consulta (ver, filtrar, ordenar, descargar, cerrar...)")
    href = info.attr("href").strip()
    if href and not href.lower().startswith(_NON_NAV_SCHEMES):
        return Decision(SAFE, "enlace de navegación" if not href.startswith("#") else "ancla dentro de la página")
    return Decision(UNKNOWN, "no se reconoce un efecto de solo lectura")


def is_search_field(info: ElementInfo) -> bool:
    if info.attr("type").lower() == "search" or (info.role or info.attr("role")).lower() in {"searchbox", "combobox"}:
        return True
    probe = _plain(" ".join((info.attr("name"), info.attr("id"), info.attr("placeholder"),
                             info.attr("aria-label"), info.attr("class"))))
    return bool(_SEARCH.search(probe)) or (info.form_role or "").lower() == "search"


# ---------------------------------------------------------------------------
# Dominios y rutas
# ---------------------------------------------------------------------------

_URL = re.compile(r"https?://[^\s\"'<>)\]]+", re.IGNORECASE)
_BARE_DOMAIN = re.compile(r"(?<![\w@/.-])((?:[a-z0-9-]+\.)+(?:com|net|org|es|io|dev|app|eu|co|uk|de|fr|it|"
                          r"pt|info|biz|gov|edu|cat|ai|us|mx|ar|cl|br))(?![\w-])", re.IGNORECASE)
_LOCAL_PATH = re.compile(r"(?:(?<=\s)|^)(~?/[^\s\"'<>]+)")


def request_domains(request: str) -> list[str]:
    hosts = []
    for url in _URL.findall(request):
        host = (urlsplit(url).hostname or "").lower()
        if host:
            hosts.append(host)
    for match in _BARE_DOMAIN.findall(_URL.sub(" ", request)):
        hosts.append(match.lower())
    return list(dict.fromkeys(hosts))


def request_paths(request: str) -> list[Path]:
    paths = []
    for raw in _LOCAL_PATH.findall(_URL.sub(" ", request)):
        path = Path(raw.rstrip(".,;:")).expanduser()
        paths.append(path if path.is_dir() else path.parent)
    return list(dict.fromkeys(paths))


_TABLE_SUFFIXES = {".csv", ".tsv", ".txt", ".xlsx", ".xlsm", ".json", ".jsonl"}


def input_file_domains(request: str, *, max_rows: int = 200, max_domains: int = 5) -> list[str]:
    """Dominios de las URLs que contienen los archivos de datos citados en la petición.

    Una petición del tipo «por cada URL del Excel...» no nombra la web: sin esto el
    reconocimiento no podría mirarla. Solo se leen las primeras filas de tablas locales.
    """
    hosts: list[str] = []
    for raw in _LOCAL_PATH.findall(_URL.sub(" ", request)):
        path = Path(raw.rstrip(".,;:\"'»)")).expanduser()
        if path.suffix.lower() not in _TABLE_SUFFIXES or not path.is_file():
            continue
        try:
            from toolset.data import tables
            fmt = {".tsv": "csv", ".txt": "csv"}.get(path.suffix.lower())
            if path.suffix.lower() in {".xlsx", ".xlsm"}:
                import openpyxl
                book = openpyxl.load_workbook(path, read_only=True, data_only=True)
                try:
                    values = [cell for sheet in book.worksheets
                              for row in sheet.iter_rows(max_row=max_rows, values_only=True) for cell in row]
                finally:
                    book.close()
            else:
                table = tables.read_table(path, fmt)
                values = [value for record in table["records"][:max_rows] for value in record.values()]
        except Exception:  # un archivo ilegible no impide el reconocimiento
            continue
        for value in values:
            if isinstance(value, str):
                for url in _URL.findall(value):
                    host = (urlsplit(url).hostname or "").lower()
                    if host and host not in hosts:
                        hosts.append(host)
        if len(hosts) >= max_domains:
            break
    return hosts[:max_domains]


def _base_host(host: str) -> str:
    host = host.lower().rstrip(".")
    return host[4:] if host.startswith("www.") else host


def host_allowed(url: str, domains: Iterable[str]) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    if not host:
        return False
    for domain in domains:
        base = _base_host(domain)
        if host == base or host.endswith("." + base):
            return True
    return False


def _inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


# ---------------------------------------------------------------------------
# Interacción con el usuario: permisos y preguntas
# ---------------------------------------------------------------------------

class ReconInteraction:
    """Permisos y preguntas. ``mode`` sólo afecta a las preguntas.

    - questions="ask": la pregunta se hace por consola; sin respuesta se usa el supuesto.
    - questions="assume": no se pregunta; se registra el supuesto propuesto.

    Los permisos concedibles se aceptan si están configurados. Si no lo están,
    se piden por consola cuando hay una terminal interactiva; en otro caso se
    deniegan. Las categorías prohibidas no se conceden nunca.
    """

    def __init__(self, *, mode: str = "assume", permissions: Iterable[str] = (),
                 input_fn: Callable[[str], str] | None = None,
                 output_fn: Callable[[str], None] | None = None,
                 interactive: bool | None = None):
        if mode not in QUESTION_MODES:
            raise ValueError(f"recon.questions debe ser uno de {QUESTION_MODES}.")
        permissions = set(permissions)
        invalid = permissions - GRANTABLE
        if invalid:
            raise ValueError("recon.permissions solo admite " + ", ".join(sorted(GRANTABLE))
                             + f"; no se pueden conceder: {', '.join(sorted(invalid))}.")
        self.mode = mode
        self.configured = frozenset(permissions)
        self.granted: set[str] = set(permissions)
        self.denied: set[str] = set()
        self._input = input_fn or input
        self._output = output_fn or (lambda text: print(text, flush=True))
        self.interactive = sys.stdin.isatty() if interactive is None else interactive
        self.log: list[dict[str, Any]] = []
        self.answers: list[dict[str, Any]] = []
        self._lock = threading.Lock()

    def _prompt(self, text: str) -> str | None:
        if not self.interactive:
            return None
        try:
            return self._input(text)
        except (EOFError, KeyboardInterrupt):
            return None

    def request_permission(self, category: str, target: str, reason: str) -> tuple[bool, str]:
        with self._lock:
            entry = {"category": category, "target": target, "reason": reason}
            if category in FORBIDDEN:
                entry.update(granted=False, source="policy")
                self.log.append(entry)
                return False, (f"Denegado por política: {CATEGORY_LABELS.get(category, category)} no está "
                               "permitido durante el reconocimiento. Regístralo en el dossier como control "
                               "con su efecto; lo hará la ejecución.")
            if category not in GRANTABLE:
                entry.update(granted=False, source="policy")
                self.log.append(entry)
                return False, f"Categoría de permiso desconocida: {category}."
            if category in self.granted:
                entry.update(granted=True, source="configured" if category in self.configured else "user")
                self.log.append(entry)
                return True, "Permiso concedido."
            if category in self.denied:
                entry.update(granted=False, source="repeated_after_denial")
                self.log.append(entry)
                return False, ("Este permiso ya se denegó en este reconocimiento; no vuelvas a pedirlo. "
                               "Anota lo que no pudiste ver y entrega el dossier con la herramienta Dossier.")
            self._output(f"\n[RECON] Permiso solicitado: {CATEGORY_LABELS.get(category, category)}\n"
                         f"  Objetivo: {target}\n  Motivo: {reason}")
            answer = self._prompt("  ¿Conceder durante este reconocimiento? [s/N]: ")
            granted = answer is not None and _plain(answer) in {"s", "si", "y", "yes"}
            source = "user" if answer is not None else "non_interactive"
            (self.granted if granted else self.denied).add(category)
            entry.update(granted=granted, source=source)
            self.log.append(entry)
            if granted:
                return True, "Permiso concedido por el usuario."
            if answer is None:
                return False, ("Permiso no configurado y no hay consola interactiva. Continúa sin esa acción "
                               "y registra en el dossier qué habría hecho falta.")
            return False, "El usuario denegó el permiso. Continúa sin esa acción."

    def ask(self, question: str, why: str, default_assumption: str) -> dict[str, Any]:
        with self._lock:
            record = {"question": question, "why": why, "default_assumption": default_assumption}
            if self.mode == "ask":
                self._output(f"\n[RECON] Pregunta: {question}\n  Por qué importa: {why}\n"
                             f"  Supuesto si no respondes: {default_assumption}")
                answer = self._prompt("  Respuesta (Enter para aceptar el supuesto): ")
                if answer is not None and answer.strip():
                    record.update(answer=answer.strip(), source="user")
                else:
                    record.update(answer=default_assumption, source="assumption")
            else:
                record.update(answer=default_assumption, source="assumption")
            self.answers.append(record)
            return record


# ---------------------------------------------------------------------------
# Política de herramientas
# ---------------------------------------------------------------------------

class Denied(Exception):
    def __init__(self, category: str, message: str):
        super().__init__(message)
        self.category = category


_CLICK_TOOLS = {"browser_click", "browser_dblclick", "browser_download"}
_FILL_TOOLS = {"browser_fill", "browser_type"}
_NAV_URL_TOOLS = {"browser_open": "url", "browser_read": "url", "browser_tab_new": "url"}
_SANDBOX_WRITE = {"browser_download": ("path",), "browser_download_wait": ("path",),
                  "browser_wait_download": ("path",), "browser_download_prepare": ("path",),
                  "browser_save_resource": ("path",), "browser_screenshot": ("path", "screenshot_dir"),
                  "system_download_file": ("path",)}
_URL_ARGS = {"browser_save_resource": "url", "system_download_file": "url"}
_READ_PATH_TOOLS = {"path"}  # argumento de lectura de system_* y document_*
_ENTER_KEYS = {"enter", "return", "numpadenter", "kpenter"}


class ReconPolicy:
    """Decide, antes de cada herramienta, si la llamada respeta el reconocimiento."""

    def __init__(self, *, domains: Iterable[str], sandbox: Path, read_roots: Iterable[Path],
                 interaction: ReconInteraction, max_tool_calls: int = 40, max_seconds: float = 300,
                 inspector: Callable[[str], ElementInfo] | None = None,
                 current_url: Callable[[], str | None] | None = None,
                 environment: dict[str, str] | None = None):
        self.domains = [_base_host(domain) for domain in domains if domain]
        self.sandbox = Path(sandbox).expanduser().resolve()
        self.read_roots = [self.sandbox, *(Path(root).expanduser().resolve() for root in read_roots)]
        self.interaction = interaction
        self.max_tool_calls = max_tool_calls
        self.max_seconds = max_seconds
        self.inspector = inspector
        self.current_url = current_url
        self.environment = dict(os.environ if environment is None else environment)
        self.started = time.monotonic()
        self.calls = 0
        self.blocked: list[dict[str, Any]] = []
        self.clicks: list[dict[str, Any]] = []
        self.last_filled: ElementInfo | None = None

    # -- presupuesto -------------------------------------------------------
    def budget_message(self) -> str | None:
        elapsed = time.monotonic() - self.started
        if self.calls >= self.max_tool_calls:
            return (f"Presupuesto agotado: {self.calls} llamadas de {self.max_tool_calls}. "
                    "No llames a más herramientas; entrega ya el dossier con lo observado.")
        if elapsed >= self.max_seconds:
            return (f"Tiempo agotado: {elapsed:.0f} s de {self.max_seconds:.0f} s. "
                    "No llames a más herramientas; entrega ya el dossier con lo observado.")
        return None

    # -- utilidades ---------------------------------------------------------
    def _require(self, category: str, target: str, reason: str):
        if category == SAFE:
            return
        if category in self.interaction.granted:
            return
        message = (f"Bloqueado ({category}: {CATEGORY_LABELS.get(category, category)}) sobre {target}: {reason}.")
        if category in FORBIDDEN:
            raise Denied(category, message + " Está prohibido durante el reconocimiento: no lo intentes por otra vía. "
                                   "Regístralo en controls con su effect y sus precondiciones.")
        raise Denied(category, message + " Si es imprescindible para planificar, solicita permiso con "
                               f"recon_request_permission(category='{category}', ...). Si no, regístralo y sigue.")

    def _sandbox_path(self, value: str) -> str:
        path = Path(value).expanduser()
        path = (path if path.is_absolute() else self.sandbox / path).resolve()
        if not _inside(path, self.sandbox):
            raise Denied(SUBMIT, f"Solo se puede escribir dentro del sandbox {self.sandbox}; ruta rechazada: {value}")
        return str(path)

    def _check_url(self, url: str, base: str | None = None):
        absolute = urljoin(base or "", url)
        scheme = urlsplit(absolute).scheme.lower()
        if scheme in {"about", "blob"} or absolute.startswith("#"):
            return absolute
        if scheme not in {"http", "https", "file"}:
            raise Denied(SUBMIT, f"Esquema de URL no permitido: {url}")
        if scheme == "file":
            self._check_read(urlsplit(absolute).path)
            return absolute
        if not host_allowed(absolute, self.domains):
            self._require(EXTERNAL_NAVIGATION, absolute,
                          f"el dominio no está en la petición ({', '.join(self.domains) or 'ninguno'})")
        return absolute

    def _check_read(self, value: str):
        path = Path(value).expanduser()
        if not path.is_absolute():
            return  # relativo al directorio de trabajo del ejecutor: el proyecto
        resolved = path.resolve()
        if not any(_inside(resolved, root) for root in self.read_roots):
            raise Denied(UNKNOWN, f"Lectura fuera de las rutas permitidas ({', '.join(map(str, self.read_roots))}): {value}")

    def _inspect(self, selector: str) -> ElementInfo:
        if self.inspector is None:
            return ElementInfo(selector=selector)
        try:
            return self.inspector(selector)
        except Exception as exc:  # no se puede comprobar: no se hace clic
            raise Denied(UNKNOWN, f"No se pudo inspeccionar {selector} antes de actuar ({exc}). "
                                  "Obtén una referencia actual con browser_snapshot y vuelve a intentarlo.")

    # -- punto de entrada ---------------------------------------------------
    def check(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        """Devuelve los argumentos (posiblemente reescritos) o lanza Denied."""
        message = self.budget_message()
        if message:
            raise Denied("budget", message)
        args = dict(args or {})

        if name in {"recon_request_permission", "recon_ask_user"}:
            return args
        if name.startswith("browser_find_") and args.get("action"):
            raise Denied(UNKNOWN, "browser_find_* con action ejecuta la acción sin comprobarla. Úsalo sin action "
                                  "para localizar el elemento y después browser_click/browser_fill con su referencia.")
        if name in _NAV_URL_TOOLS and args.get(_NAV_URL_TOOLS[name]):
            args[_NAV_URL_TOOLS[name]] = self._check_url(str(args[_NAV_URL_TOOLS[name]]))
        if name in _URL_ARGS and args.get(_URL_ARGS[name]):
            base = self.current_url() if self.current_url else None
            args[_URL_ARGS[name]] = self._check_url(str(args[_URL_ARGS[name]]), base)
        if name == "system_download_file" and (args.get("secret_headers") or args.get("bearer_ref")):
            self._require(LOGIN, "system_download_file", "usa credenciales")
        for key in _SANDBOX_WRITE.get(name, ()):
            if args.get(key):
                args[key] = self._sandbox_path(str(args[key]))
        if name == "browser_screenshot" and not args.get("path") and not args.get("screenshot_dir"):
            args["screenshot_dir"] = str(self.sandbox / "screenshots")
        if (name.startswith("system_") or name.startswith("document_")) and name not in _URL_ARGS:
            if args.get("path"):
                self._check_read(str(args["path"]))

        if name in _CLICK_TOOLS and args.get("selector"):
            info = self._inspect(str(args["selector"]))
            decision = classify_element(info)
            href = info.attr("href").strip()
            if decision.allowed and href and not href.lower().startswith(_NON_NAV_SCHEMES) and not href.startswith("#"):
                self._check_url(href, self.current_url() if self.current_url else None)
            record = {"tool": name, "selector": args["selector"], "label": info.text[:120],
                      "category": decision.category, "reason": decision.reason}
            self.clicks.append(record)
            self._require(decision.category, f"{args['selector']} «{info.text[:80]}»", decision.reason)
        elif name in _FILL_TOOLS and args.get("selector"):
            info = self._inspect(str(args["selector"]))
            field_type = info.attr("type").lower()
            if field_type == "file":
                self._require(UPLOAD, str(args["selector"]), "es un selector de archivos")
            if field_type == "password" or re.search(r"password|contrasena|passwd|\bpin\b", info.label()):
                self._require(LOGIN, str(args["selector"]), "es un campo de contraseña")
            text = str(args.get("text") or "")
            if text.startswith("env:"):
                self._require(LOGIN, str(args["selector"]), "usa una credencial")
                variable = text[4:]
                if variable not in self.environment:
                    raise Denied(LOGIN, f"La variable de entorno {variable} no existe.")
                args["text"] = self.environment[variable]
            self.last_filled = info
        elif name == "browser_press":
            key = _plain(args.get("key")).replace(" ", "")
            if key in _ENTER_KEYS:
                last = self.last_filled
                if last is None or not is_search_field(last):
                    if not (LOGIN in self.interaction.granted and last is not None):
                        self._require(SUBMIT, "tecla Enter", "puede enviar el formulario activo "
                                      "(solo se permite en campos de búsqueda)")
        elif name == "browser_dialog_accept":
            self._require(DIALOG_ACCEPT, "diálogo del navegador", "aceptar puede confirmar una acción")
        self.calls += 1
        return args

    def record_block(self, name: str, args: dict[str, Any], error: Denied):
        self.blocked.append({"tool": name, "args": {k: v for k, v in (args or {}).items() if k != "text"},
                             "category": error.category, "message": str(error)})

    def summary(self) -> dict[str, Any]:
        return {"tool_calls": self.calls, "max_tool_calls": self.max_tool_calls,
                "elapsed_seconds": round(time.monotonic() - self.started, 2),
                "domains": self.domains, "sandbox": str(self.sandbox),
                "blocked": self.blocked, "clicks": self.clicks,
                "permissions": self.interaction.log, "answers": self.interaction.answers}


# ---------------------------------------------------------------------------
# Inspección real de un control con agent-browser
# ---------------------------------------------------------------------------

_INSPECT_ATTRIBUTES = ("id", "type", "href", "role", "class", "aria-label", "aria-expanded", "title", "value",
                       "name", "placeholder", "formaction", "data-toggle", "data-bs-toggle", "data-action",
                       "onclick", "rel", "target", "download", "alt")

_FORM_SCRIPT = """(() => {
  const query = __QUERY__;
  let element = null;
  try { element = query.id ? document.getElementById(query.id) : document.querySelector(query.selector); }
  catch (error) { return {found: false}; }
  if (!element) return {found: false};
  const form = element.form || element.closest('form');
  const context = [];
  for (let node = element.parentElement, hops = 0; node && hops < 6; node = node.parentElement, hops++) {
    const marker = [node.id, node.className && String(node.className), node.getAttribute('role'),
                    node.getAttribute('aria-label')].filter(Boolean).join(' ');
    if (marker) context.push(marker);
  }
  return {found: true, tag: element.tagName.toLowerCase(), in_form: !!form,
          form_method: form ? (form.getAttribute('method') || 'get').toLowerCase() : null,
          form_role: form ? form.getAttribute('role') : null, context: context.join(' | ').slice(0, 600)};
})()"""


def _cli_data(executor, argv: list[str]) -> dict[str, Any]:
    outer = json.loads(executor.run(argv))
    if not outer.get("ok"):
        raise RuntimeError(outer.get("error") or outer.get("stderr") or "comando fallido")
    inner = json.loads(outer.get("stdout") or "{}")
    if isinstance(inner, dict) and inner.get("success") is False:
        raise RuntimeError(inner.get("error") or "comando fallido")
    data = inner.get("data", inner) if isinstance(inner, dict) else {}
    return data if isinstance(data, dict) else {}


def make_browser_inspector(executor) -> Callable[[str], ElementInfo]:
    def inspect(selector: str) -> ElementInfo:
        attributes = {name: _cli_data(executor, ["get", "attr", selector, name]).get("value")
                      for name in _INSPECT_ATTRIBUTES}
        text = str(_cli_data(executor, ["get", "text", selector]).get("text") or "").strip()
        info = ElementInfo(selector=selector, text=text, attributes=attributes)
        query = ({"id": attributes["id"]} if attributes.get("id") else
                 {"selector": selector} if not selector.startswith("@") else None)
        if query is not None:
            script = _FORM_SCRIPT.replace("__QUERY__", json.dumps(query, ensure_ascii=True))
            result = _cli_data(executor, ["eval", script]).get("result") or {}
            if result.get("found"):
                info.tag = result.get("tag")
                info.in_form = result.get("in_form")
                info.form_method = result.get("form_method")
                info.form_role = result.get("form_role")
                info.context = result.get("context") or ""
        if info.tag is None:
            info.tag = "a" if attributes.get("href") is not None else None
        return info

    return inspect


def make_current_url(executor) -> Callable[[], str | None]:
    def current() -> str | None:
        try:
            return _cli_data(executor, ["get", "url"]).get("url")
        except Exception:
            return None

    return current
