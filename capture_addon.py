"""Addon de mitmproxy: captura SOLO el `deviceId` real del teléfono.

Lo usa `entrenate_capture_*` (server.py) para el wizard de deviceId: en vez de
acuñar un id sintético, capturamos el `deviceId` que la app oficial ya tiene
confiado en el backend (la salida a `blocked_case_b`).

Regla de credenciales: este addon NO persiste
passwords, tokens ni flujos crudos. Escribe únicamente {device_id, nickname} en el
archivo apuntado por ENTRENATE_CAPTURE_OUT y nada más. Mientras mitmdump corre, el
tráfico del teléfono se descifra en memoria (no se guarda); se apaga con capture_stop.

El `deviceId` viaja en el BODY (no en headers) de los flujos de login/magic-link/2FA/
cambio-de-centro. Matcheamos cualquier request a *.trainingym.com cuyo body JSON traiga
`deviceId`, así funciona con el login normal y con esos otros flujos.

mitmproxy descomprime el body solo (get_text) -> evita el gotcha del gzip.
"""
import json
import os

OUT = os.environ.get("ENTRENATE_CAPTURE_OUT")


def request(flow) -> None:  # mitmproxy invoca este hook por cada request
    if not OUT:
        return
    if "trainingym.com" not in flow.request.pretty_host:
        return
    try:
        body = json.loads(flow.request.get_text() or "")
    except Exception:
        return
    if not isinstance(body, dict):
        return
    dev = body.get("deviceId")
    if not dev:
        return
    # Solo deviceId + nickname. NUNCA la password ni el token.
    try:
        with open(OUT, "w") as f:
            json.dump({"device_id": dev, "nickname": body.get("nickname")}, f)
    except Exception:
        pass
