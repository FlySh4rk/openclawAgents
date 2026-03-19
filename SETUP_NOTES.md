# Setup OpenClaw (Fase 0)

Queste note sono basate sulla documentazione ufficiale:
- https://docs.openclaw.ai/install
- https://docs.openclaw.ai/install/docker
- https://docs.openclaw.ai/gateway/authentication
- https://docs.openclaw.ai/gateway/tools-invoke-http-api

## 1) Come si installa OpenClaw

OpenClaw **non** si installa via `pip`.
Le opzioni ufficiali sono:

### Opzione consigliata (script installer)

```bash
curl -fsSL https://openclaw.ai/install.sh | bash
```

Questo comando installa la CLI (`openclaw`) e avvia onboarding.

### Opzione npm (manuale)

```bash
npm install -g openclaw@latest
openclaw onboard --install-daemon
```

### Opzione Docker (deploy containerizzato)

OpenClaw supporta installazione Docker ufficiale.
Immagine ufficiale:

```bash
ghcr.io/openclaw/openclaw:latest
```

## 2) Ultima versione stabile

Al momento della verifica:
- npm latest: `2026.3.13`
- GitHub release stabile: `v2026.3.13-1` (release recovery della stessa base `2026.3.13`)

## 3) API key / token: come si ottiene

OpenClaw usa due livelli distinti:

1. **Provider API keys** (OpenAI, Anthropic, ecc.)
   - si creano nel portale del provider (es. OpenAI)
   - si esportano come env var (`OPENAI_API_KEY`, ecc.)
   - verificabili con:
     ```bash
     openclaw models status
     openclaw doctor
     ```

2. **Gateway token OpenClaw** per chiamare API HTTP/WS del gateway
   - in setup Docker viene generato automaticamente da `docker-setup.sh` e scritto in `.env` come token gateway
   - per chiamate HTTP (`/tools/invoke`) si passa come:
     `Authorization: Bearer <OPENCLAW_GATEWAY_TOKEN>`

Nota: nella documentazione ufficiale è centrale il `OPENCLAW_GATEWAY_TOKEN`; la variabile `OPENCLAW_API_KEY` non risulta il meccanismo primario del gateway.

## 4) Comandi esatti richiesti

### 4.1 Installare OpenClaw in locale (CLI)

```bash
curl -fsSL https://openclaw.ai/install.sh | bash
```

oppure:

```bash
npm install -g openclaw@latest
openclaw onboard --install-daemon
```

### 4.2 Configurare API key provider

```bash
export OPENAI_API_KEY="sk-..."
openclaw models status
openclaw doctor
```

Per setup persistente daemon:

```bash
cat >> ~/.openclaw/.env <<'EOF'
OPENAI_API_KEY=sk-...
EOF
```

### 4.3 Verificare che OpenClaw funzioni

```bash
openclaw doctor
openclaw status
openclaw gateway health --url ws://127.0.0.1:18789
```

Per installazione Docker, health autenticato:

```bash
docker compose exec openclaw-gateway node dist/index.js health --token "$OPENCLAW_GATEWAY_TOKEN"
```

