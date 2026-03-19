# AI Agent Platform Demo

## Prerequisiti
- Docker e Docker Compose >= 2.x
- Account OpenAI con credito
- Bot Discord configurato (guida: `SETUP_NOTES.md`)
- Google Sheets di test configurato (guida: `SETUP_NOTES.md`)

## Avvio rapido
```bash
cp .env.example .env
# Compila .env con le tue credenziali
./scripts/start_demo.sh
```

## Come usare la demo
1. Apri http://localhost:3000 per la dashboard.
2. Su Discord usa `/track-hours` per tracciare ore.
3. Usa i bottoni in dashboard per Project Setup e Code Review.

## Reset
```bash
./scripts/reset_demo.sh
```

Se un container non parte:
```bash
docker compose logs -f [nome-container]
```
