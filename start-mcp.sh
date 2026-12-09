#!/bin/bash
DIR="$(cd "$(dirname "$0")" && pwd)"

set -a
source "$DIR/.env"
set +a

export SSL_CERT_FILE="$("$DIR/.venv/bin/python" -c 'import certifi; print(certifi.where())')"

export MCP_TRANSPORT=stdio
exec "$DIR/.venv/bin/python" "$DIR/server.py"
