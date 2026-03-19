#!/bin/bash

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

echo "[1/7] Verifica file .env"
if [[ ! -f ".env" ]]; then
  cp .env.example .env
  echo "Creato .env da .env.example. Compila le credenziali prima di proseguire."
fi

echo "[2/7] Verifica OPENAI_API_KEY"
OPENAI_KEY="$(grep -E '^OPENAI_API_KEY=' .env | cut -d'=' -f2- || true)"
if [[ -z "$OPENAI_KEY" || "$OPENAI_KEY" == "sk-proj-your-key-here" ]]; then
  echo "Errore: OPENAI_API_KEY non configurata in .env"
  exit 1
fi

echo "[3/7] Verifica DISCORD_BOT_TOKEN"
DISCORD_TOKEN="$(grep -E '^DISCORD_BOT_TOKEN=' .env | cut -d'=' -f2- || true)"
if [[ -z "$DISCORD_TOKEN" || "$DISCORD_TOKEN" == "MT-your-token-here" ]]; then
  echo "Errore: DISCORD_BOT_TOKEN non configurata in .env"
  exit 1
fi

echo "[4/7] Avvio stack Docker"
docker compose up --build -d

echo "[5/7] Attesa servizi healthy (poll ogni 3s)"
SERVICES=(
  postgres
  redis
  pgadmin
  openclaw
  agent-time-tracking
  discord-bot
  agent-project-setup
  agent-code-review
  api-gateway
  demo-ui
  nginx
)

MAX_ATTEMPTS=120
ATTEMPT=0

while true; do
  ATTEMPT=$((ATTEMPT + 1))
  if [[ "$ATTEMPT" -gt "$MAX_ATTEMPTS" ]]; then
    echo "Timeout health check. Stato corrente:"
    docker compose ps
    exit 1
  fi

  JSON_LINES="$(docker compose ps --format json || true)"
  if [[ -z "$JSON_LINES" ]]; then
    echo "Nessun container trovato. Riprovo..."
    sleep 3
    continue
  fi

  if python3 - "$JSON_LINES" "${SERVICES[@]}" <<'PY'
import json
import sys

raw = sys.argv[1]
required = sys.argv[2:]
containers = {}
for line in raw.splitlines():
    line = line.strip()
    if not line:
        continue
    data = json.loads(line)
    containers[data.get("Service", "")] = data

missing = [svc for svc in required if svc not in containers]
if missing:
    print("Mancano servizi:", ", ".join(missing))
    sys.exit(1)

not_ready = []
for svc in required:
    status = str(containers[svc].get("State", "")).lower()
    health = str(containers[svc].get("Health", "")).lower()
    if svc == "discord-bot":
        if status != "running":
            not_ready.append(f"{svc}(state={status}, health={health or 'n/a'})")
    else:
        if status != "running" or health not in {"healthy", ""}:
            not_ready.append(f"{svc}(state={status}, health={health or 'n/a'})")

if not_ready:
    print("Non ancora ready:", "; ".join(not_ready))
    sys.exit(1)
PY
  then
    break
  fi

  sleep 3
done

echo "[6/7] Servizi disponibili"
echo "Demo UI:     http://localhost:3000"
echo "API Gateway: http://localhost:8000"
echo "pgAdmin:     http://localhost:5050"

echo "[7/7] Test bot Discord"
echo "1) Apri il tuo server Discord di test."
echo "2) Esegui /track-hours e invia una registrazione."
echo "3) Esegui /download-from-jira per import da Tempo."
echo "Se un servizio non parte, usa: docker compose logs -f [nome-container]"

