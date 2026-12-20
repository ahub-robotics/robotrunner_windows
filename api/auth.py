"""
Authentication decorators for API and Web routes.

Provides three authentication strategies:
    - @require_token: API-only (Bearer token in Authorization header)
    - @require_auth: Hybrid (session for web, token for API)
    - @require_auth_sse: SSE-specific (sends error via event stream)
    - @require_console_or_token: endpoints que llama Robot Console (/run, /stop, /status...).
      La consola no manda cabecera Authorization: sin cabecera, la petición se valida
      contra la propia consola (ver ``console_request_allowed``).
"""
import time

import requests
from functools import wraps
from flask import jsonify, request, session, redirect, url_for, Response


def get_server():
    """
    Get the global server instance.
    
    Import here to avoid circular dependencies.
    """
    from . import _server
    return _server


def require_token(f):
    """
    Decorador que verifica el token de autenticación en las peticiones API.

    El token DEBE venir en el header Authorization:
    - Header: Authorization: Bearer <token>
    - O alternativamente: Authorization: <token>

    Returns:
        401: Si el token no está presente en el header
        403: Si el token es inválido
    """
    @wraps(f)
    def decorated_function(*args, **kwargs):
        server = get_server()
        
        # Obtener el token del header Authorization
        auth_header = request.headers.get('Authorization')

        # Verificar si se proporcionó un token
        if not auth_header:
            return jsonify({
                'error': 'Token de autenticación requerido',
                'message': 'Debe proporcionar un token en el header Authorization'
            }), 401

        # Extraer el token (soporta "Bearer <token>" o solo "<token>")
        token = auth_header
        if auth_header.startswith('Bearer '):
            token = auth_header[7:]  # Remover "Bearer "

        # Verificar que el token sea válido
        if token != server.token:
            return jsonify({
                'error': 'Token inválido',
                'message': 'El token proporcionado no es válido'
            }), 403

        # Token válido, continuar con la petición
        return f(*args, **kwargs)

    return decorated_function


def require_auth(f):
    """
    Decorador híbrido que verifica autenticación para API y Web.

    Para API:
        - Token en header Authorization: Bearer <token>

    Para Web (Navegador):
        - Sesión activa con token validado

    Returns:
        - Redirect a /login: Si accede desde navegador sin sesión
        - 401/403: Si es petición API sin token válido
    """
    @wraps(f)
    def decorated_function(*args, **kwargs):
        server = get_server()
        
        # Verificar si ya está autenticado por sesión (navegador web)
        if 'authenticated' in session and session['authenticated']:
            return f(*args, **kwargs)

        # Verificar si hay token en el header Authorization (API)
        auth_header = request.headers.get('Authorization')
        if auth_header:
            # Extraer el token (soporta "Bearer <token>" o solo "<token>")
            token = auth_header
            if auth_header.startswith('Bearer '):
                token = auth_header[7:]  # Remover "Bearer "

            if token == server.token:
                # Token válido, continuar
                return f(*args, **kwargs)
            else:
                return jsonify({
                    'error': 'Token inválido',
                    'message': 'El token proporcionado no es válido'
                }), 403

        # Si no es JSON y no tiene sesión, redirigir a login
        return redirect(url_for('web_auth.login'))

    return decorated_function


def require_auth_sse(f):
    """
    Decorador de autenticación especial para endpoints SSE.

    No redirecciona, sino que envía un mensaje de error via SSE
    si no está autenticado.
    """
    @wraps(f)
    def decorated_function(*args, **kwargs):
        server = get_server()
        
        # Verificar si ya está autenticado por sesión (navegador web)
        if 'authenticated' in session and session['authenticated']:
            print("[STREAM-FEED] ✅ Autenticado via sesión")
            return f(*args, **kwargs)

        # Verificar si hay token en el header Authorization (API)
        auth_header = request.headers.get('Authorization')
        if auth_header:
            token = auth_header
            if auth_header.startswith('Bearer '):
                token = auth_header[7:]

            if token == server.token:
                print("[STREAM-FEED] ✅ Autenticado via token")
                return f(*args, **kwargs)

        # Si no está autenticado, enviar error via SSE
        print("[STREAM-FEED] ❌ Acceso no autenticado")

        def send_error():
            yield "data: error_unauthorized\n\n"

        # Headers seguros para WSGI/Waitress (sin 'Connection')
        return Response(
            send_error(),
            mimetype='text/event-stream',
            headers={
                'Cache-Control': 'no-cache',
                'X-Accel-Buffering': 'no'
            }
        )

    return decorated_function


# ---------------------------------------------------------------------------
# Peticiones de Robot Console
# ---------------------------------------------------------------------------
# Robot Console llama a /run, /stop, /pause, /resume, /block, /status y /execution sin
# cabecera Authorization (solo /status lleva machine_id y license_key). En lugar de abrir
# esos endpoints, el runner comprueba con su propio token en la API de la consola que la
# ejecución citada existe y está asignada a esta máquina.

_CONFIRMED_TTL_SECONDS = 600
_confirmed_executions = {}


def _request_execution_id():
    """Id de ejecución que trae la petición: ?id=, ?execution_id= o el JSON de /run."""
    execution_id = request.args.get('id') or request.args.get('execution_id')
    if not execution_id and request.method == 'POST':
        data = request.get_json(silent=True)
        if isinstance(data, dict):
            execution_id = data.get('execution') or data.get('execution_id')
    return str(execution_id) if execution_id else None


def console_confirms_execution(server, execution_id, timeout=10):
    """True si la consola dice que ``execution_id`` existe y es de esta máquina."""
    if not execution_id or not getattr(server, 'token', None) or not getattr(server, 'url', None):
        return False
    cached = _confirmed_executions.get(execution_id)
    if cached and time.monotonic() - cached < _CONFIRMED_TTL_SECONDS:
        return True
    protocol = getattr(server, 'http_protocol', None) or 'https://'
    endpoint = f"{protocol}{server.url}/api/executions/{execution_id}/"
    try:
        response = requests.get(endpoint, headers={'Authorization': f'Token {server.token}'}, timeout=timeout)
    except requests.RequestException:
        return False
    if response.status_code != 200:
        return False
    try:
        machine = response.json().get('Machine')
    except ValueError:
        return False
    if str(machine) != str(server.machine_id):
        return False
    _confirmed_executions[execution_id] = time.monotonic()
    return True


def console_request_allowed(server):
    """Decide si una petición sin cabecera Authorization viene de la consola.

    - /status: machine_id y license_key coinciden con los de esta máquina.
    - /run, /execution, /stop (y cualquiera con id de ejecución): la consola confirma
      que la ejecución es de esta máquina.
    - /pause, /resume (sin id): solo si hay una ejecución en curso confirmada por la consola.
    - /block (sin id): la consola lo llama justo antes de /run; solo marca la máquina
      como ocupada, así que se acepta si no hay una ejecución en curso.
    """
    path = request.path.rstrip('/')
    if path == '/status':
        return (bool(server.machine_id) and request.args.get('machine_id') == str(server.machine_id)
                and bool(server.license_key) and request.args.get('license_key') == str(server.license_key))
    execution_id = _request_execution_id()
    if execution_id:
        return console_confirms_execution(server, execution_id)
    current = getattr(server, 'execution_id', None)
    if path in ('/pause', '/resume'):
        return bool(current) and console_confirms_execution(server, str(current))
    if path == '/block':
        return True
    return False


def require_console_or_token(f):
    """Como @require_token, pero sin cabecera acepta las peticiones de Robot Console.

    Con cabecera Authorization se valida el token igual que @require_token (403 si no
    coincide). Sin cabecera, ``console_request_allowed`` decide; si no, 401.
    """
    @wraps(f)
    def decorated_function(*args, **kwargs):
        server = get_server()
        auth_header = request.headers.get('Authorization')
        if auth_header:
            token = auth_header[7:] if auth_header.startswith('Bearer ') else auth_header
            if token != server.token:
                return jsonify({
                    'error': 'Token inválido',
                    'message': 'El token proporcionado no es válido'
                }), 403
            return f(*args, **kwargs)
        if console_request_allowed(server):
            return f(*args, **kwargs)
        return jsonify({
            'error': 'Token de autenticación requerido',
            'message': 'Debe proporcionar un token en el header Authorization'
        }), 401

    return decorated_function
