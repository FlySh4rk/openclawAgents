#!/bin/bash

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

echo "[1/4] Arresto stack Docker"
docker compose down

echo "[2/4] Rimozione volume Postgres (con conferma)"
PROJECT_NAME="$(basename "$ROOT_DIR")"
CANDIDATE_VOLUMES=(
  "postgres_data"
  "${PROJECT_NAME}_postgres_data"
)

for VOL in "${CANDIDATE_VOLUMES[@]}"; do
  if docker volume inspect "$VOL" >/dev/null 2>&1; then
    read -r -p "Vuoi rimuovere il volume '$VOL'? [y/N] " CONFIRM
    if [[ "$CONFIRM" =~ ^[Yy]$ ]]; then
      docker volume rm "$VOL"
      echo "Volume '$VOL' rimosso."
    else
      echo "Volume '$VOL' mantenuto."
    fi
  fi
done

echo "[3/4] Pulizia log SSE"
mkdir -p scripts/.sse_logs
rm -f scripts/.sse_logs/*.log /tmp/ai-agent-sse*.log 2>/dev/null || true

echo "[4/4] Reset completato"
echo "Ambiente demo ripristinato con successo."

