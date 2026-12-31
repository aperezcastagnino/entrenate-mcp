#!/usr/bin/env bash
# Instala/actualiza el MCP de Entrenate en Claude Code, apuntando a ESTE repo.
#
# El server se corre con `uv run --script server.py` desde la ruta del repo, así que
# "actualizar en base a main" = git pull (el MCP corre siempre el archivo actual);
# re-correr este script solo hace falta si cambia la ruta del repo o la versión de uv.
#
# Variables opcionales:
#   MCP_NAME   nombre del server en Claude Code   (default: entrenate)
#   MCP_SCOPE  scope: user | local | project      (default: user)
#   UV_BIN     ruta al binario de uv a mano        (default: autodetect)
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SERVER="$SCRIPT_DIR/server.py"
NAME="${MCP_NAME:-entrenate}"
SCOPE="${MCP_SCOPE:-user}"

if [ ! -f "$SERVER" ]; then
  echo "No encuentro server.py en $SCRIPT_DIR" >&2
  exit 1
fi

# Resolver el binario REAL de uv. Preferimos `asdf which uv` porque `uv` a secas suele
# resolver al *shim* de asdf, que hace fallar el spawn del MCP (-32000).
UV="${UV_BIN:-}"
[ -z "$UV" ] && UV="$(asdf which uv 2>/dev/null || true)"
[ -z "$UV" ] && UV="$(command -v uv || true)"
if [ -z "$UV" ]; then
  echo "No encontré 'uv'. Instalalo (https://docs.astral.sh/uv/) o exportá UV_BIN." >&2
  exit 1
fi
case "$UV" in
  */.asdf/shims/*)
    echo "AVISO: 'uv' resolvió al shim de asdf ($UV), que suele fallar el spawn (-32000)." >&2
    echo "       Corré:  UV_BIN=\$(asdf which uv) ./install.sh" >&2
    ;;
esac

echo "uv:      $UV"
echo "server:  $SERVER"
echo "name:    $NAME (scope: $SCOPE)"

# Re-registro idempotente.
claude mcp remove "$NAME" >/dev/null 2>&1 || true
claude mcp add "$NAME" -s "$SCOPE" -- "$UV" run --script "$SERVER"

echo
echo "Listo. Verificá con:  claude mcp get $NAME"
echo "Reiniciá Claude Code para que cargue el server."
