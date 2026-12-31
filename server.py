# /// script
# requires-python = ">=3.10"
# dependencies = ["mcp>=2", "signalrcore>=0.9.5"]
# ///
"""
MCP server de Entrenate (envuelve el backend del gimnasio; white-label ENTRENATE MVD).

Envuelve lo que descubrimos decompilando el APK:

  LOGIN
    POST https://member.trainingym.com/api/v2/auth/list?language_code=en-US
    headers: Content-Type: application/json, User-Agent: android, x-idtgcustom: 3079
    body:    {"nickname": <user>, "password": <pass>, "deviceId": <string>}

  RESERVAS (base https://booking.trainingym.com, headers autenticados)
    Content-Type: application/json, User-Agent: android,
    X-accesstoken: <token>, X-idcenter: <centerId>
    - GET  /api/v2.2/bookings/members/me/app/next?includeWaitQueue=true   (mis reservas)
    - GET  /api/v2.2/calendar/app?startDateTime=Y/M/D&endDateTime=Y/M/D&includeGuests=true
    - GET  /api/v3/customers/schedule?idSchedule=<id>&includeGuests=true   (detalle)
    - POST /api/v2/bookings/schedules/<id>            (reservar)
    - POST /api/v2/bookings/schedules/<id>/cancel     (cancelar)

  RESERVAR / CANCELAR — requiere SignalR (verificado en vivo)
    El POST responde 202 vacío; el resultado real se empuja por el hub
    wss://realtime.trainingym.com/bookinghub?idcenter=<centerId>.
    IMPORTANTE: el `connectionClientId` NO puede ser cualquier string. El backend
    solo concreta la reserva si ese id corresponde a una conexión SignalR VIVA
    (probado: con un id random el POST da 202 pero la reserva nunca aparece).
    Flujo: abrir el hub (header Authorization: <token>), tomar el `connectionId`
    que el server manda en `onConnectedAsync`, POST con ese id, y esperar el push
    scheduleBookingBooked / scheduleBookingCanceled / scheduleBookingError.

Diseño clave (login): por defecto NO hace falta conocer el FID de nadie. El deviceId
se acuña acá (uuid5 sobre el email), estable por usuario y sobrevive el cambio de
celular. Eso funciona si la cuenta nunca se ató a la app oficial (gana el primer login).

  WIZARD deviceId (entrenate_capture_*) — salida a blocked_case_b
    Si la cuenta ya la usa la app oficial, el login sintético da `blocked_case_b`
    (perfiles sin token: el device confiado es el teléfono). entrenate_capture_start
    levanta un mitmdump local; el usuario apunta el proxy del teléfono ahí, confía el
    CA (mitm.it) y hace login en la app; el addon (capture_addon.py) extrae SOLO el
    `deviceId` real. entrenate_capture_stop lo guarda como propio y apaga el proxy, así
    el MCP se presenta como ese device confiado (teléfono y MCP conviven, sin pedirle
    al gimnasio que desvincule). Prioridad del id: explícito → capturado (config) →
    sintético (ver _effective_device_id). Requiere mitmproxy instalado.

Credenciales: por defecto los tokens/credenciales llegan como argumentos y no se
guardan. Opcionalmente, `entrenate_login` PERSISTE la password en el Keychain de
macOS (base64) y {nickname, deviceId} en ~/.config/entrenate-mcp/config.json (0600),
para que el resto de las tools funcionen sin token y el server se re-loguee solo al
expirar. `entrenate_forget` borra todo eso.

Correr suelto:   uv run --script server.py
Registrar:       claude mcp add entrenate -- uv run --script /ABS/PATH/server.py
"""
from __future__ import annotations

import base64
import json
import os
import shutil
import signal
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

# El SDK renombró FastMCP -> MCPServer en versiones recientes. Import robusto:
try:
    from mcp.server import MCPServer as _McpApp  # SDK nuevo (>= ~1.15)
except ImportError:  # pragma: no cover
    from mcp.server.fastmcp import FastMCP as _McpApp  # SDK 1.x
from mcp.types import Icon

LOGIN_BASE = "https://member.trainingym.com"
LOGIN_ENDPOINT = "/api/v2/auth/list"
LANG = "en-US"
ID_TG_CUSTOM = "3079"

BOOKING_BASE = "https://booking.trainingym.com"
# Hub SignalR de la app (lo usan reservar/cancelar):
SIGNALR_BASE = "https://realtime.trainingym.com"  # wss .../bookinghub?idcenter=<id>

# Namespace propio de Entrenate para derivar deviceId determinístico por usuario.
ENTRENATE_NS = uuid.UUID("6f4d9b2e-1a3c-4e8f-9b0d-2c5a7e1f8a44")

ICON_PATH = Path(__file__).resolve().parent / "assets" / "icon-128.png"


def _icons() -> list[Icon] | None:
    """Ícono de la app como data URI (el repo puede ser privado: una URL no serviría)."""
    try:
        data = base64.b64encode(ICON_PATH.read_bytes()).decode("ascii")
    except OSError:
        return None  # sin ícono el server funciona igual
    return [Icon(src=f"data:image/png;base64,{data}", mimeType="image/png", sizes=["128x128"])]


mcp = _McpApp("entrenate", icons=_icons())


# --------------------------------------------------------------------------- #
# Login
# --------------------------------------------------------------------------- #
def _device_id_for(email: str) -> str:
    return str(uuid.uuid5(ENTRENATE_NS, email.strip().lower()))


def _effective_device_id(nickname: str, explicit: str | None = None) -> str:
    """deviceId a usar para `nickname`, en orden de prioridad:

    1) el `explicit` que llegue por argumento,
    2) el guardado en config (típicamente CAPTURADO del teléfono real con el wizard
       entrenate_capture_*; es la salida a `blocked_case_b`),
    3) el sintético determinístico (uuid5 sobre el email).

    Así, una vez capturado el deviceId real, las tools de login lo usan solas sin
    tener que pasarlo a mano."""
    if explicit:
        return explicit
    cfg = _config_read()
    stored_nick = str(cfg.get("nickname") or "").strip().lower()
    if cfg.get("device_id") and nickname.strip().lower() == stored_nick:
        return cfg["device_id"]
    return _device_id_for(nickname)


def _raw_login(nickname: str, password: str, device_id: str) -> tuple[int, object]:
    url = f"{LOGIN_BASE}{LOGIN_ENDPOINT}?language_code={LANG}"
    body = json.dumps(
        {"nickname": nickname, "password": password, "deviceId": device_id}
    ).encode()
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("User-Agent", "android")
    req.add_header("x-idtgcustom", ID_TG_CUSTOM)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, json.loads(r.read().decode() or "null")
    except urllib.error.HTTPError as e:
        try:
            payload = json.loads(e.read().decode() or "null")
        except Exception:
            payload = None
        return e.code, payload


def _login_impl(nickname: str, password: str, device_id: str | None = None) -> dict:
    dev = _effective_device_id(nickname, device_id)
    status, data = _raw_login(nickname, password, dev)

    profiles_in = data if isinstance(data, list) else []
    profiles = []
    token = None
    for p in profiles_in:
        if not isinstance(p, dict):
            continue
        p_token = p.get("token")
        if p_token and token is None:
            token = p_token
        profiles.append(
            {
                "name": p.get("name"),
                "lastname": p.get("lastname"),
                "idUser": p.get("idUser"),
                "token_present": bool(p_token),
                "token": p_token,
                "centers": [
                    {
                        "id": c.get("id"),
                        "name": c.get("name"),
                        "isDeviceBlocked": c.get("isDeviceBlocked"),
                        "isRequiredMember2FA": c.get("isRequiredMember2FA"),
                    }
                    for c in (p.get("centers") or [])
                ],
            }
        )

    usable = token is not None
    hint = "usable" if usable else ("blocked_case_b" if profiles else "error")
    return {
        "usable": usable,
        "token": token,
        "device_id_used": dev,
        "http_status": status,
        "profiles": profiles,
        "hint": hint,
        "raw": data,
    }


# --------------------------------------------------------------------------- #
# Credenciales persistidas (Keychain de macOS + config no-secreto) y cache de token
# --------------------------------------------------------------------------- #
KEYCHAIN_SERVICE = "entrenate-mcp"
CONFIG_DIR = os.path.expanduser("~/.config/entrenate-mcp")
CONFIG_PATH = os.path.join(CONFIG_DIR, "config.json")

# Wizard de captura de deviceId (mitmproxy). Todo lo runtime vive bajo capture/ y se
# borra en capture_stop; el addon está versionado junto a server.py.
CAPTURE_DIR = os.path.join(CONFIG_DIR, "capture")
CAPTURE_OUT = os.path.join(CAPTURE_DIR, "result.json")   # {device_id, nickname} (sin secretos)
CAPTURE_STATE = os.path.join(CAPTURE_DIR, "state.json")  # {capture_id, pid, port, started}
CAPTURE_LOG = os.path.join(CAPTURE_DIR, "mitm.log")      # stderr de mitmdump (diagnóstico)
CAPTURE_ADDON = os.path.join(os.path.dirname(os.path.abspath(__file__)), "capture_addon.py")
CAPTURE_PORT_DEFAULT = 8080


class _NoCreds(Exception):
    """No hay credenciales guardadas (hay que llamar entrenate_login)."""


class _LoginFailed(Exception):
    """El re-login con las credenciales guardadas no dio un token usable."""


def _kc_set_password(nickname: str, password: str) -> None:
    """Guarda la password en el Keychain. La codifica en base64 para que sea SIEMPRE
    ASCII: así `security -w` la devuelve tal cual (con no-ASCII la devolvería en hex).
    `-T /usr/bin/security` pre-autoriza la lectura headless (sin prompt GUI)."""
    blob = base64.b64encode(password.encode("utf-8")).decode("ascii")
    subprocess.run(
        ["security", "add-generic-password", "-U",
         "-a", nickname, "-s", KEYCHAIN_SERVICE, "-w", blob,
         "-T", "/usr/bin/security"],
        check=True, capture_output=True, text=True,
    )


def _kc_get_password(nickname: str) -> str | None:
    r = subprocess.run(
        ["security", "find-generic-password", "-a", nickname, "-s", KEYCHAIN_SERVICE, "-w"],
        capture_output=True, text=True,
    )
    if r.returncode != 0:
        return None
    raw = r.stdout.strip()
    if not raw:
        return None
    try:  # lo guardamos siempre en base64
        return base64.b64decode(raw, validate=True).decode("utf-8")
    except Exception:  # defensivo: si algo quedó guardado en claro
        return raw


def _kc_delete_password(nickname: str) -> None:
    subprocess.run(
        ["security", "delete-generic-password", "-a", nickname, "-s", KEYCHAIN_SERVICE],
        capture_output=True, text=True,
    )


def _config_read() -> dict:
    try:
        with open(CONFIG_PATH, "r") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _config_write(cfg: dict) -> None:
    os.makedirs(CONFIG_DIR, exist_ok=True)
    fd = os.open(CONFIG_PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(cfg, f, indent=2)


def _stored_credentials(nickname: str) -> dict | None:
    """Junta password (Keychain) + deviceId (config, o derivado) para `nickname`."""
    pw = _kc_get_password(nickname)
    if pw is None:
        return None
    cfg = _config_read()
    device_id = cfg.get("device_id") if nickname == cfg.get("nickname") else _device_id_for(nickname)
    return {"nickname": nickname, "password": pw, "device_id": device_id}


# --------------------------------------------------------------------------- #
# Wizard de captura de deviceId (mitmproxy). Levanta un proxy, el usuario pone
# el teléfono a apuntar ahí y hace login en la app oficial; el addon captura el
# `deviceId` real y lo guardamos como propio (salida a blocked_case_b).
# --------------------------------------------------------------------------- #
def _lan_ip() -> str:
    """IP LAN de la Mac para que el teléfono la use como proxy. Prueba en0/en1
    (Wi-Fi típico en macOS) y si no cae al truco del socket UDP (no manda nada)."""
    for iface in ("en0", "en1"):
        try:
            out = subprocess.run(
                ["ipconfig", "getifaddr", iface],
                capture_output=True, text=True, timeout=3,
            )
            ip = out.stdout.strip()
            if ip:
                return ip
        except Exception:
            pass
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
        finally:
            s.close()
    except Exception:
        return "127.0.0.1"


def _pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
        return True
    except (OSError, ProcessLookupError):
        return False


def _capture_state_read() -> dict:
    try:
        with open(CAPTURE_STATE, "r") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _capture_state_write(state: dict) -> None:
    os.makedirs(CAPTURE_DIR, exist_ok=True)
    with open(CAPTURE_STATE, "w") as f:
        json.dump(state, f, indent=2)


def _capture_result_read() -> dict | None:
    try:
        with open(CAPTURE_OUT, "r") as f:
            data = json.load(f)
        return data if isinstance(data, dict) and data.get("device_id") else None
    except (FileNotFoundError, json.JSONDecodeError):
        return None


def _capture_cleanup_files() -> None:
    """Borra los archivos runtime del proxy (resultado, estado, log). El result
    NUNCA tiene secretos, pero igual no queremos dejar basura entre sesiones."""
    for path in (CAPTURE_OUT, CAPTURE_STATE, CAPTURE_LOG):
        try:
            os.remove(path)
        except FileNotFoundError:
            pass


def _capture_kill(pid: int | None) -> None:
    """Baja el mitmdump: primero el pid guardado, después un pkill del addon por
    las dudas (mismo espíritu que `pkill -f mitmdump` de la regla de captura)."""
    if pid and _pid_alive(pid):
        try:
            os.killpg(os.getpgid(pid), signal.SIGTERM)
        except (OSError, ProcessLookupError):
            try:
                os.kill(pid, signal.SIGTERM)
            except (OSError, ProcessLookupError):
                pass
        for _ in range(20):  # esperar hasta ~2s a que muera
            if not _pid_alive(pid):
                break
            time.sleep(0.1)
        if _pid_alive(pid):
            try:
                os.killpg(os.getpgid(pid), signal.SIGKILL)
            except (OSError, ProcessLookupError):
                pass
    try:
        subprocess.run(
            ["pkill", "-f", os.path.basename(CAPTURE_ADDON)],
            capture_output=True, timeout=5,
        )
    except Exception:
        pass


# Cache de sesión en memoria (por nickname): {token, device_id, centers, exp}
_session: dict[str, dict] = {}
_session_lock = threading.Lock()


def _jwt_exp(token: str) -> int | None:
    """`exp` (epoch) si el token fuera un JWT legible, o None.

    OJO: el token real del backend es un **JWE** (JWT cifrado, 5 segmentos, payload
    encriptado por el server con PBES2), así que el `exp` NO se puede leer del cliente
    -> esto devuelve None con los tokens reales. Por eso la reconexión es REACTIVA:
    se re-loguea ante un 401 (ver _refresh_token) y en cada arranque del proceso
    (cache vacía). Dejamos el parseo por si en algún flujo llega un JWT plano."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)  # padding base64url
        return json.loads(base64.urlsafe_b64decode(payload)).get("exp")
    except Exception:
        return None


def _token_expired(exp: int | None) -> bool:
    if exp is None:
        return False  # token opaco (JWE): lo tratamos como válido; un 401 lo refresca
    return exp - 60 <= time.time()  # margen de 60s


def _session_from_login(nickname: str, device_id: str | None, res: dict) -> dict:
    profiles = res.get("profiles") or []
    centers = (profiles[0].get("centers") if profiles else []) or []
    sess = {
        "token": res["token"],
        "device_id": device_id,
        "centers": centers,
        "exp": _jwt_exp(res["token"]),
    }
    _session[nickname] = sess
    return sess


def _get_session(nickname: str | None = None) -> dict:
    """Devuelve una sesión con token válido para `nickname` (o el default guardado),
    re-logueando con las credenciales del Keychain si no hay token o si expiró."""
    with _session_lock:
        nick = nickname or _config_read().get("nickname")
        if not nick:
            raise _NoCreds(
                "No hay credenciales guardadas. Corré entrenate_login(nickname, password) una vez."
            )
        sess = _session.get(nick)
        if sess and sess.get("token") and not _token_expired(sess.get("exp")):
            return sess
        creds = _stored_credentials(nick)
        if not creds or not creds.get("password"):
            raise _NoCreds(f"No hay password guardada para {nick}. Corré entrenate_login.")
        res = _login_impl(nick, creds["password"], creds.get("device_id"))
        if not res.get("usable"):
            raise _LoginFailed(
                f"Re-login no usable para {nick} (hint={res.get('hint')}). "
                "Revisá credenciales/device con entrenate_login."
            )
        return _session_from_login(nick, creds.get("device_id"), res)


def _refresh_token(nickname: str | None = None) -> str:
    """Fuerza re-login (para reintento reactivo ante un 401) y devuelve el token nuevo."""
    with _session_lock:
        _session.pop(nickname or _config_read().get("nickname"), None)
    return _get_session(nickname)["token"]


def _resolve_auth(token: str | None, center_id: str | None, nickname: str | None) -> dict:
    """Resuelve (token, center_id) para una tool.

    - Si viene `token`, se usa tal cual (modo explícito).
    - Si no, se toma de la sesión guardada (re-login automático si hace falta).
    - Para el centro: si hay uno solo, se elige solo; si hay varios y falta `center_id`,
      se devuelve needs_center + la lista para que el modelo pregunte (política
      "preguntar cada vez").

    Devuelve {ok: True, token, center_id, from_store} o un dict con ok=False y
    needs_login / needs_center / error (que la tool retorna directo)."""
    from_store = False
    if not token:
        try:
            sess = _get_session(nickname)
        except _NoCreds as e:
            return {"ok": False, "needs_login": True, "message": str(e)}
        except _LoginFailed as e:
            return {"ok": False, "error": str(e)}
        token = sess["token"]
        from_store = True
        centers = sess.get("centers") or []
        if not center_id:
            if len(centers) == 1:
                center_id = centers[0].get("id")
            else:
                return {
                    "ok": False,
                    "needs_center": True,
                    "message": "¿En qué centro? Pasá center_id.",
                    "centers": [{"id": c.get("id"), "name": c.get("name")} for c in centers],
                }
    if not center_id:
        return {"ok": False, "needs_center": True,
                "message": "Falta center_id (o guardá una cuenta con entrenate_login).",
                "centers": []}
    return {"ok": True, "token": token, "center_id": center_id, "from_store": from_store}


# --------------------------------------------------------------------------- #
# HTTP autenticado (reservas)
# --------------------------------------------------------------------------- #
def _auth_headers(token: str, center_id: str) -> dict[str, str]:
    return {
        "Content-Type": "application/json",
        "User-Agent": "android",
        "X-accesstoken": token,
        "X-idcenter": str(center_id),
    }


def _activity_name(act: dict) -> str | None:
    if not isinstance(act, dict):
        return None
    name = act.get("name") or act.get("activityName")
    if name:
        return name
    desc = act.get("description") or ""
    first = next((ln.strip() for ln in desc.splitlines() if ln.strip()), "")
    return first or None


def _sched_summary(s: dict, date: str | None = None) -> dict:
    """Resumen compacto de una clase/horario (los objetos crudos traen ~30 campos)."""
    bi = s.get("bookingInfo") or {}
    return {
        "id_schedule": s.get("id"),
        "activity": _activity_name(s.get("activity") or {}),
        "date": date,
        "start": s.get("timeStart"),
        "end": s.get("timeEnd"),
        "room": (s.get("room") or {}).get("room"),
        "booked": bi.get("bookedPlaces"),
        "capacity": s.get("capacityAssistant") or bi.get("maxSeatOnline"),
        "reservable": bi.get("isReservable"),
        "credits": bi.get("amountCredits") if bi.get("isPayment") else 0,
        "state": s.get("bookingState"),
        "state_text": s.get("bookingStateText"),  # p.ej. "Reservar ya" / "Cancelar reserva"
    }


def _summarize_calendar(data) -> list[dict]:
    """Aplana data.calendar[] -> lista de resúmenes de clases con su fecha."""
    out: list[dict] = []
    cal = data.get("calendar") if isinstance(data, dict) else None
    for day in cal or []:
        date = day.get("dateProgram")
        for s in day.get("schedules") or []:
            out.append(_sched_summary(s, date))
    return out


def _http(method: str, url: str, token: str, center_id: str, body: dict | None = None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    for k, v in _auth_headers(token, center_id).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            raw = r.read().decode() or "null"
            try:
                return r.status, json.loads(raw)
            except json.JSONDecodeError:
                return r.status, raw
    except urllib.error.HTTPError as e:
        try:
            payload = json.loads(e.read().decode() or "null")
        except Exception:
            payload = None
        return e.code, payload


# --------------------------------------------------------------------------- #
# Reservar / cancelar (via SignalR — connectionId real + verificación)
# --------------------------------------------------------------------------- #
def _contains_value(obj, target) -> bool:
    """Busca recursivamente `target` en un JSON anidado (compara como string,
    así matchea venga el id como int o como str)."""
    if isinstance(obj, dict):
        return any(_contains_value(v, target) for v in obj.values())
    if isinstance(obj, list):
        return any(_contains_value(v, target) for v in obj)
    return obj is not None and str(obj) == str(target)


_RESERVATIONS_URL = (
    f"{BOOKING_BASE}/api/v2.2/bookings/members/me/app/next?includeWaitQueue=true"
)


_SIGNALR_TIMEOUT = 15  # segundos de espera para el connectionId y para el push


def _book_or_cancel(
    token: str,
    center_id: str,
    action: str,          # "book" | "cancel"
    id_schedule: int,
    extra_body: dict,
) -> dict:
    """Reserva/cancela vía SignalR y verifica releyendo mis reservas.

    Mecanismo real (verificado en vivo): el backend SOLO concreta la operación si
    el `connectionClientId` del body es el `connectionId` de una conexión SignalR
    viva. Por eso:
      1) abrimos el hub /bookinghub?idcenter=<center> (header Authorization: token),
      2) tomamos el connectionId que el server empuja en `onConnectedAsync`,
      3) POST de reservar/cancelar con ese id,
      4) esperamos el push scheduleBookingBooked | Canceled | Error,
      5) doble-check releyendo mis reservas (ground truth).

    Devuelve: ok, action, id_schedule, http_status, signalr_event, booking_exception,
              verified_in_reservations, connection_id, reservations_after.
    """
    try:
        from signalrcore.hub_connection_builder import HubConnectionBuilder
    except ImportError:  # pragma: no cover
        return {"ok": False, "action": action, "id_schedule": id_schedule,
                "error": "falta la dependencia 'signalrcore' (está en el bloque PEP 723)."}

    import logging as _logging

    url = f"{SIGNALR_BASE}/bookinghub?idcenter={center_id}"
    hub = (
        HubConnectionBuilder()
        .with_url(url, options={"headers": {"Authorization": token}})
        .configure_logging(_logging.CRITICAL)  # nada a stdout: es el canal MCP
        .build()
    )

    state: dict = {}
    conn_evt = threading.Event()
    done_evt = threading.Event()

    def _on_conn(a):
        o = a[0] if a else None
        state["conn"] = o.get("connectionId") if isinstance(o, dict) else o
        conn_evt.set()

    def _on_result(kind):
        def handler(a):
            state["event"] = kind
            state["payload"] = a[0] if a else None
            done_evt.set()
        return handler

    hub.on("onConnectedAsync", _on_conn)
    hub.on("scheduleBookingBooked", _on_result("booked"))
    hub.on("scheduleBookingCanceled", _on_result("canceled"))
    hub.on("scheduleBookingError", _on_result("error"))

    conn = None
    http_status = None
    auth_failed = False
    try:
        try:
            hub.start()
        except Exception as e:  # negotiate del hub suele dar 401 si el token expiró
            if "401" in str(e) or "Unauthorized" in str(e).lower() or "authoriz" in str(e).lower():
                return {"ok": False, "action": action, "id_schedule": id_schedule,
                        "auth_failed": True,
                        "error": f"el hub SignalR rechazó el token (auth): {e}"}
            raise
        if not conn_evt.wait(_SIGNALR_TIMEOUT):
            return {"ok": False, "action": action, "id_schedule": id_schedule,
                    "error": "el hub SignalR no envió connectionId (onConnectedAsync)."}
        conn = state["conn"]

        path = (
            f"/api/v2/bookings/schedules/{id_schedule}"
            if action == "book"
            else f"/api/v2/bookings/schedules/{id_schedule}/cancel"
        )
        body = {"connectionClientId": conn, **extra_body}
        http_status, _ = _http("POST", f"{BOOKING_BASE}{path}", token, center_id, body)
        if http_status == 401:
            auth_failed = True
        else:
            done_evt.wait(_SIGNALR_TIMEOUT)
    finally:
        try:
            hub.stop()
        except Exception:
            pass

    if auth_failed:  # que el caller reintente con token fresco
        return {"ok": False, "action": action, "id_schedule": id_schedule,
                "http_status": http_status, "auth_failed": True,
                "error": "el backend rechazó el token (401)."}

    event = state.get("event")
    booking_exception = None
    if event == "error":
        try:
            booking_exception = json.loads(state.get("payload")).get("bookingException")
        except Exception:
            booking_exception = state.get("payload")

    # ground truth: releer mis reservas
    _, r_data = _http("GET", _RESERVATIONS_URL, token, center_id)
    present = _contains_value(r_data, id_schedule)
    verified = present if action == "book" else not present

    return {
        "ok": bool(verified),
        "action": action,
        "id_schedule": id_schedule,
        "http_status": http_status,
        "signalr_event": event,             # booked | canceled | error | None (timeout)
        "booking_exception": booking_exception,  # {code, msg, ...} si el server rechazó
        "verified_in_reservations": verified,
        "connection_id": conn,
        "reservations_after": _summarize_calendar(r_data),
    }


# --------------------------------------------------------------------------- #
# Tools
# --------------------------------------------------------------------------- #
@mcp.tool()
def entrenate_device_id(email: str) -> str:
    """Devuelve el deviceId determinístico de Entrenate para un email.

    Estable por usuario (mismo email -> mismo id), no requiere guardar nada.
    Este es el string que se manda como `deviceId` en el login.
    """
    return _device_id_for(email)


@mcp.tool()
def entrenate_login_check(nickname: str, password: str, device_id: str | None = None) -> dict:
    """Loguea contra el backend e interpreta el estado del dispositivo (login "crudo").

    Args:
        nickname: email / usuario del socio.
        password: contraseña (no se guarda en ningún lado).
        device_id: opcional. Si se omite uso el guardado en config (capturado con
            entrenate_capture_*) o el sintético derivado del `nickname`.

    Returns dict con: usable, token, device_id_used, http_status, profiles[], hint, raw.
      profiles[].token trae el accesstoken de cada perfil (para las tools de reservas).
      profiles[].centers[].id es el X-idcenter a usar.
      hint: "usable" | "blocked_case_b" | "error".
    """
    return _login_impl(nickname, password, device_id)


@mcp.tool()
def entrenate_login(
    nickname: str,
    password: str,
    device_id: str | None = None,
    save: bool = True,
) -> dict:
    """Loguea y (por defecto) GUARDA las credenciales, para no volver a pasar token.

    Persiste la password en el Keychain de macOS (base64) y {nickname, deviceId} en
    ~/.config/entrenate-mcp/config.json (permisos 0600). Después las demás tools
    (reservas/calendario/reservar/cancelar) funcionan SIN `token`: el server se
    re-loguea solo cuando el token expira. Se guarda como cuenta por defecto.

    OJO: la password que tipees queda en el historial de este chat. Usá `save=False`
    para probar el login sin persistir nada. `entrenate_forget` borra lo guardado.

    Args:
        nickname: email / usuario del socio.
        password: contraseña.
        device_id: opcional; si se omite uso el guardado en config (deviceId CAPTURADO
            con entrenate_capture_*) o, si no hay, el sintético (uuid5 estable).
        save: si True (default) persiste; si False solo valida.

    Returns: usable, hint, http_status, device_id_used, centers[], saved, message.
      Si hint == "blocked_case_b" agrega next_step="entrenate_capture_start" (la cuenta
      ya está atada al teléfono; corré el wizard para capturar su deviceId real).
    """
    dev = _effective_device_id(nickname, device_id)
    res = _login_impl(nickname, password, dev)
    out = {
        "usable": res.get("usable"),
        "hint": res.get("hint"),
        "http_status": res.get("http_status"),
        "device_id_used": dev,
    }
    if not res.get("usable"):
        out["saved"] = False
        out["profiles"] = res.get("profiles")
        if res.get("hint") == "blocked_case_b":
            # La cuenta ya está atada al teléfono (app oficial). Salida self-serve:
            # el wizard captura el deviceId real del teléfono. No guardo nada todavía.
            out["next_step"] = "entrenate_capture_start"
            out["message"] = (
                "Login no usable (blocked_case_b): la cuenta ya está atada a tu teléfono "
                "(app oficial). No hace falta desvincular nada en el gimnasio: corré el "
                "wizard entrenate_capture_start para capturar el deviceId real del "
                "teléfono; después este mismo login va a andar solo."
            )
        else:
            out["message"] = (
                f"Login no usable (hint={res.get('hint')}): no guardo nada. "
                "Revisá usuario/contraseña."
            )
        return out
    profiles = res.get("profiles") or []
    centers = (profiles[0].get("centers") if profiles else []) or []
    out["centers"] = [{"id": c.get("id"), "name": c.get("name")} for c in centers]
    if save:
        _kc_set_password(nickname, password)
        cfg = _config_read()
        cfg["nickname"] = nickname
        cfg["device_id"] = dev
        _config_write(cfg)
        _session_from_login(nickname, dev, res)  # cachear el token ya logueado
        out["saved"] = True
        out["message"] = (
            "Credenciales guardadas (Keychain + config 0600). Ya podés usar las otras "
            "tools sin pasar token; me re-logueo solo al expirar. Borralas con entrenate_forget."
        )
    else:
        out["saved"] = False
        out["message"] = "Login OK. No guardé nada (save=False)."
    return out


@mcp.tool()
def entrenate_reservations(
    token: str | None = None,
    center_id: str | None = None,
    nickname: str | None = None,
    include_raw: bool = False,
) -> dict:
    """Lista MIS clases anotadas (reservas próximas, incluye lista de espera).

    GET /api/v2.2/bookings/members/me/app/next?includeWaitQueue=true

    Args:
        token: X-accesstoken. OPCIONAL: si se omite, uso las credenciales guardadas
               con entrenate_login (re-login automático al expirar).
        center_id: X-idcenter. OPCIONAL con credenciales guardadas (si hay un solo
               centro lo elijo solo; si hay varios te pido cuál).
        nickname: opcional, para elegir cuál cuenta guardada usar (si hay más de una).
        include_raw: si True agrega la respuesta cruda completa (grande).

    Returns: http_status, count, reservations[] (resumen: id_schedule, activity,
             date, start/end, room, state_text, ...), y raw si include_raw.
    Si faltan credenciales devuelve needs_login; si falta el centro, needs_center + centers[].
    """
    auth = _resolve_auth(token, center_id, nickname)
    if not auth.get("ok"):
        return auth
    token, center_id, from_store = auth["token"], auth["center_id"], auth["from_store"]
    status, data = _http("GET", _RESERVATIONS_URL, token, center_id)
    if status == 401 and from_store:
        token = _refresh_token(nickname)
        status, data = _http("GET", _RESERVATIONS_URL, token, center_id)
    reservations = _summarize_calendar(data)
    out = {"http_status": status, "count": len(reservations), "reservations": reservations}
    if include_raw:
        out["raw"] = data
    return out


@mcp.tool()
def entrenate_calendar(
    date: str,
    token: str | None = None,
    center_id: str | None = None,
    nickname: str | None = None,
    end_date: str | None = None,
    include_raw: bool = False,
) -> dict:
    """Lista las clases del calendario para reservar, en un día (o rango).

    GET /api/v2.2/calendar/app?startDateTime=Y/M/D&endDateTime=Y/M/D&includeGuests=true

    Args:
        date: día en formato YYYY-MM-DD (o YYYY/MM/DD).
        token: X-accesstoken. OPCIONAL: si se omite uso las credenciales guardadas.
        center_id: X-idcenter. OPCIONAL con credenciales guardadas.
        nickname: opcional, para elegir cuál cuenta guardada usar.
        end_date: opcional; si se omite, se usa `date` (un solo día, como la app).
        include_raw: si True agrega la respuesta cruda completa (grande).

    Returns: http_status, count, classes[] (resumen con id_schedule para reservar,
             activity, start/end, cupos, state_text), y raw si include_raw.
    """
    auth = _resolve_auth(token, center_id, nickname)
    if not auth.get("ok"):
        return auth
    token, center_id, from_store = auth["token"], auth["center_id"], auth["from_store"]
    start = date.replace("-", "/")
    end = (end_date or date).replace("-", "/")
    url = (
        f"{BOOKING_BASE}/api/v2.2/calendar/app"
        f"?startDateTime={start}&endDateTime={end}&includeGuests=true"
    )
    status, data = _http("GET", url, token, center_id)
    if status == 401 and from_store:
        token = _refresh_token(nickname)
        status, data = _http("GET", url, token, center_id)
    classes = _summarize_calendar(data)
    out = {"http_status": status, "count": len(classes), "classes": classes}
    if include_raw:
        out["raw"] = data
    return out


@mcp.tool()
def entrenate_class_details(
    id_schedule: int,
    token: str | None = None,
    center_id: str | None = None,
    nickname: str | None = None,
) -> dict:
    """Detalle de una clase/horario (cupos, posiciones, invitados).

    GET /api/v3/customers/schedule?idSchedule=<id>&includeGuests=true
    token/center_id OPCIONALES: si se omiten uso las credenciales guardadas.
    """
    auth = _resolve_auth(token, center_id, nickname)
    if not auth.get("ok"):
        return auth
    token, center_id, from_store = auth["token"], auth["center_id"], auth["from_store"]
    url = f"{BOOKING_BASE}/api/v3/customers/schedule?idSchedule={id_schedule}&includeGuests=true"
    status, data = _http("GET", url, token, center_id)
    if status == 401 and from_store:
        token = _refresh_token(nickname)
        status, data = _http("GET", url, token, center_id)
    return {"http_status": status, "data": data}


@mcp.tool()
def entrenate_book(
    id_schedule: int,
    token: str | None = None,
    center_id: str | None = None,
    nickname: str | None = None,
    booked_seat: int | None = None,
    id_position: str | None = None,
    force_buy_with_credits: bool = False,
) -> dict:
    """Reserva (te anota) en una clase, vía SignalR + verificación.

    Abre el hub, usa el connectionId real, hace el POST y espera el push del server;
    confirma releyendo mis reservas. POST /api/v2/bookings/schedules/<id_schedule>

    Args:
        id_schedule: id de la clase (de entrenate_calendar).
        token, center_id: OPCIONALES; si se omiten uso las credenciales guardadas
            (re-login automático al expirar).
        nickname: opcional, para elegir cuál cuenta guardada usar.
        booked_seat: asiento numerado, si la clase lo pide.
        id_position: posición (bici/box/etc.), si la clase lo pide.
        force_buy_with_credits: forzar pago con créditos.

    Returns: ok, signalr_event, booking_exception, verified_in_reservations,
             http_status, connection_id, reservations_after.
    Si falla por regla de negocio (p.ej. ya anotado a esa actividad ese día),
    signalr_event="error" y booking_exception trae {code, msg}.
    """
    auth = _resolve_auth(token, center_id, nickname)
    if not auth.get("ok"):
        return auth
    extra = {
        "bookedSeat": booked_seat,
        "forceBuyWithCredits": force_buy_with_credits,
        "idPosition": id_position,
        "idGuest": None,
    }
    r = _book_or_cancel(auth["token"], auth["center_id"], "book", id_schedule, extra)
    if r.get("auth_failed") and auth["from_store"]:  # token murió: re-login y reintento
        r = _book_or_cancel(_refresh_token(nickname), auth["center_id"], "book", id_schedule, extra)
    return r


@mcp.tool()
def entrenate_cancel(
    id_schedule: int,
    token: str | None = None,
    center_id: str | None = None,
    nickname: str | None = None,
) -> dict:
    """Cancela / te borra de una clase reservada, vía SignalR + verificación.

    Mismo mecanismo que reservar: connectionId real, POST, push del server, y
    confirma releyendo que la clase ya no está.
    POST /api/v2/bookings/schedules/<id_schedule>/cancel

    token/center_id OPCIONALES: si se omiten uso las credenciales guardadas.

    Returns: ok, signalr_event, booking_exception, verified_in_reservations,
             http_status, connection_id, reservations_after.
    """
    auth = _resolve_auth(token, center_id, nickname)
    if not auth.get("ok"):
        return auth
    r = _book_or_cancel(auth["token"], auth["center_id"], "cancel", id_schedule, {"idGuest": None})
    if r.get("auth_failed") and auth["from_store"]:  # token murió: re-login y reintento
        r = _book_or_cancel(_refresh_token(nickname), auth["center_id"], "cancel", id_schedule, {"idGuest": None})
    return r


@mcp.tool()
def entrenate_status() -> dict:
    """Estado de las credenciales guardadas y del token en cache (sin revelar secretos).

    Returns: stored_nickname, device_id, password_in_keychain, token_cached,
             token_valid, token_exp_epoch, centers[], config_path.
    """
    cfg = _config_read()
    nick = cfg.get("nickname")
    has_pw = bool(_kc_get_password(nick)) if nick else False
    sess = _session.get(nick) if nick else None
    token_valid = bool(sess and sess.get("token") and not _token_expired(sess.get("exp")))
    dev = cfg.get("device_id")
    # "captured" = un id real del teléfono (distinto del sintético) traído por el wizard;
    # "derived" = el uuid5 sobre el email; None si no hay cuenta guardada.
    if not dev or not nick:
        dev_source = None
    else:
        dev_source = "derived" if dev == _device_id_for(nick) else "captured"
    return {
        "stored_nickname": nick,
        "device_id": dev,
        "device_id_source": dev_source,
        "password_in_keychain": has_pw,
        "token_cached": bool(sess),
        "token_valid": token_valid,
        "token_exp_epoch": sess.get("exp") if sess else None,
        "centers": [
            {"id": c.get("id"), "name": c.get("name")}
            for c in (sess.get("centers") if sess else [])
        ],
        "config_path": CONFIG_PATH,
    }


@mcp.tool()
def entrenate_forget(nickname: str | None = None) -> dict:
    """Olvida las credenciales guardadas: borra la password del Keychain, el token en
    cache y (si es la cuenta por defecto) el config.json.

    Args:
        nickname: cuál olvidar; si se omite, la cuenta por defecto guardada.
    """
    cfg = _config_read()
    nick = nickname or cfg.get("nickname")
    if not nick:
        return {"forgotten": None, "message": "No había credenciales guardadas."}
    _kc_delete_password(nick)
    with _session_lock:
        _session.pop(nick, None)
    config_removed = False
    if nick == cfg.get("nickname"):
        try:
            os.remove(CONFIG_PATH)
            config_removed = True
        except FileNotFoundError:
            pass
    return {
        "forgotten": nick,
        "config_removed": config_removed,
        "message": "Password borrada del Keychain y credenciales olvidadas.",
    }


@mcp.tool()
def entrenate_capture_start(port: int = CAPTURE_PORT_DEFAULT) -> dict:
    """Arranca el wizard para capturar el `deviceId` REAL del teléfono (mitmproxy).

    Para qué: si el login te da `blocked_case_b`, la cuenta ya está atada al teléfono
    (app oficial). En vez de pedirle al gimnasio que la desvincule, capturamos el
    `deviceId` que el teléfono ya tiene confiado y lo usamos como propio; así el MCP
    y el teléfono conviven con el mismo id. También sirve para conseguir un id usable
    de entrada sin pelear con el binding.

    Levanta un `mitmdump` local con un addon que extrae ÚNICAMENTE el `deviceId`
    (nunca password ni token). Después de arrancar, guiá al usuario con los `pasos`
    que devuelve: poner el proxy en el Wi-Fi del teléfono, confiar el CA de mitm
    (`mitm.it`) y hacer login en la app oficial. Luego llamá `entrenate_capture_status`
    para ver si ya llegó y `entrenate_capture_stop` para guardarlo y apagar el proxy.

    Requiere `mitmdump` (mitmproxy) instalado. Es idempotente: si ya hay una captura
    viva la reusa. Una sola captura activa a la vez.

    Args:
        port: puerto del proxy (default 8080).

    Returns: running, proxy_host, proxy_port, ca_url, pasos[], capture_id, already_running.
    """
    if not shutil.which("mitmdump"):
        return {
            "running": False,
            "error": "mitmdump_not_found",
            "message": "Falta mitmdump. Instalá mitmproxy (brew install mitmproxy) y reintentá.",
        }

    state = _capture_state_read()
    if _pid_alive(state.get("pid")):
        host = state.get("proxy_host") or _lan_ip()
        return {
            "running": True,
            "already_running": True,
            "proxy_host": host,
            "proxy_port": state.get("port"),
            "ca_url": "http://mitm.it",
            "capture_id": state.get("capture_id"),
            "pasos": _capture_pasos(host, state.get("port")),
            "message": "Ya había una captura corriendo; la reuso.",
        }

    # Empezar limpio: sin resultado viejo que confunda al status.
    _capture_cleanup_files()
    os.makedirs(CAPTURE_DIR, exist_ok=True)

    env = dict(os.environ, ENTRENATE_CAPTURE_OUT=CAPTURE_OUT)
    log = open(CAPTURE_LOG, "w")
    try:
        proc = subprocess.Popen(
            ["mitmdump", "-q", "-p", str(port), "-s", CAPTURE_ADDON],
            stdout=subprocess.DEVNULL,
            stderr=log,
            env=env,
            start_new_session=True,  # su propio grupo => lo podemos matar entero
        )
    except Exception as e:  # noqa: BLE001
        log.close()
        return {"running": False, "error": "spawn_failed", "message": str(e)}

    time.sleep(1.5)  # darle un momento; si el puerto está ocupado, muere ya
    if proc.poll() is not None:
        log.close()
        detail = ""
        try:
            with open(CAPTURE_LOG, "r") as f:
                detail = f.read().strip()[-500:]
        except Exception:
            pass
        _capture_cleanup_files()
        return {
            "running": False,
            "error": "mitmdump_exited",
            "message": f"mitmdump terminó al arrancar (¿puerto {port} ocupado?).",
            "detail": detail,
        }

    host = _lan_ip()
    capture_id = uuid.uuid4().hex[:8]
    _capture_state_write(
        {"capture_id": capture_id, "pid": proc.pid, "port": port, "proxy_host": host}
    )
    return {
        "running": True,
        "already_running": False,
        "proxy_host": host,
        "proxy_port": port,
        "ca_url": "http://mitm.it",
        "capture_id": capture_id,
        "pasos": _capture_pasos(host, port),
    }


def _capture_pasos(host: str, port) -> list[str]:
    return [
        f"En el teléfono, Wi-Fi (misma red que esta Mac) → proxy manual: {host} : {port}.",
        "Abrí Safari/Chrome y entrá a http://mitm.it → instalá y CONFIÁ el certificado "
        "de mitmproxy (iOS: Ajustes → General → Información → Certificados de confianza).",
        "Abrí la app oficial (ENTRENATE MVD) y hacé login (o cerrá y volvé a entrar).",
        "Avisame y chequeo con entrenate_capture_status; cuando aparezca el deviceId "
        "corro entrenate_capture_stop para guardarlo y apagar el proxy.",
        "Después acordate de sacar el proxy manual del Wi-Fi del teléfono.",
    ]


@mcp.tool()
def entrenate_capture_status(capture_id: str | None = None) -> dict:
    """Chequea el wizard de captura: si el proxy sigue vivo y si ya llegó el deviceId.

    Llamalo después de `entrenate_capture_start`, cuando el usuario dice que ya hizo
    login en la app. Si `captured` es true, corré `entrenate_capture_stop` para
    guardarlo y apagar el proxy.

    Args:
        capture_id: opcional; el que devolvió capture_start (solo para chequear que
            hablamos de la misma sesión).

    Returns: running, captured, device_id, nickname, proxy_host, proxy_port, capture_id.
    """
    state = _capture_state_read()
    if not state:
        return {"running": False, "captured": False, "message": "No hay ninguna captura activa."}
    if capture_id and state.get("capture_id") and capture_id != state.get("capture_id"):
        return {
            "running": _pid_alive(state.get("pid")),
            "captured": False,
            "message": f"capture_id no coincide (activa: {state.get('capture_id')}).",
        }
    result = _capture_result_read()
    return {
        "running": _pid_alive(state.get("pid")),
        "captured": bool(result),
        "device_id": result.get("device_id") if result else None,
        "nickname": result.get("nickname") if result else None,
        "proxy_host": state.get("proxy_host"),
        "proxy_port": state.get("port"),
        "capture_id": state.get("capture_id"),
    }


@mcp.tool()
def entrenate_capture_stop(
    capture_id: str | None = None,
    save: bool = True,
    nickname: str | None = None,
) -> dict:
    """Termina el wizard: apaga el proxy, guarda el `deviceId` capturado y limpia todo.

    Baja el `mitmdump`, y si hubo captura y `save=True` persiste el `deviceId` real en
    el config (asociado al nickname). A partir de ahí `entrenate_login` usa ese id (ver
    prioridad en `entrenate_status.device_id_source`). Borra los archivos temporales
    del proxy (regla de captura: no dejar nada dando vueltas).

    Si ya hay una password guardada en el Keychain para ese nickname, además reintenta
    un login para confirmar que el id capturado da un token usable.

    Args:
        capture_id: opcional; el de capture_start.
        save: si False, apaga el proxy y limpia pero NO guarda el deviceId.
        nickname: a qué cuenta asociar el deviceId. Si se omite, uso el `nickname` que
            haya venido en la captura, y si no, el guardado en config.

    Returns: stopped, captured, saved, device_id, nickname, verified, cleaned.
    """
    state = _capture_state_read()
    result = _capture_result_read()  # leer ANTES de matar/limpiar

    _capture_kill(state.get("pid"))

    device_id = result.get("device_id") if result else None
    cap_nick = (result.get("nickname") if result else None)
    cfg = _config_read()
    target_nick = nickname or cap_nick or cfg.get("nickname")

    saved = False
    verified = None
    if save and device_id and target_nick:
        cfg["nickname"] = target_nick
        cfg["device_id"] = device_id
        _config_write(cfg)
        saved = True
        with _session_lock:
            _session.pop(target_nick, None)  # forzar re-login con el id nuevo
        # Si tenemos la password guardada, confirmamos que el id capturado sirve.
        pw = _kc_get_password(target_nick)
        if pw:
            try:
                res = _login_impl(target_nick, pw, device_id)
                verified = bool(res.get("usable"))
            except Exception:  # noqa: BLE001
                verified = None

    _capture_cleanup_files()

    msg = "Proxy apagado."
    if saved:
        msg = f"deviceId capturado y guardado para {target_nick}. Proxy apagado."
    elif device_id and not save:
        msg = "deviceId capturado pero NO guardado (save=False). Proxy apagado."
    elif not device_id:
        msg = "No se capturó ningún deviceId (¿hiciste login con el proxy puesto?). Proxy apagado."
    return {
        "stopped": True,
        "captured": bool(device_id),
        "saved": saved,
        "device_id": device_id,
        "nickname": target_nick if saved else cap_nick,
        "verified": verified,
        "cleaned": True,
        "message": msg,
    }


if __name__ == "__main__":
    mcp.run()
