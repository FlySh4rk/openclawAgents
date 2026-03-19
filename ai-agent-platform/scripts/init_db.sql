CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS "uuid-ossp";

CREATE TABLE IF NOT EXISTS documents (
    id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    content TEXT NOT NULL,
    embedding vector(3072),
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    hash VARCHAR(64) UNIQUE NOT NULL,
    created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_documents_embedding_hnsw_halfvec
ON documents USING hnsw ((embedding::halfvec(3072)) halfvec_cosine_ops);

CREATE TABLE IF NOT EXISTS agent_runs (
    id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    agent_id VARCHAR(128) NOT NULL,
    trigger_type VARCHAR(64) NOT NULL,
    status VARCHAR(64) NOT NULL,
    input JSONB NOT NULL DEFAULT '{}'::jsonb,
    output JSONB NOT NULL DEFAULT '{}'::jsonb,
    tokens_used INTEGER NOT NULL DEFAULT 0,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    started_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT NOW(),
    completed_at TIMESTAMP WITHOUT TIME ZONE
);

CREATE INDEX IF NOT EXISTS idx_agent_runs_agent_id ON agent_runs (agent_id);
CREATE INDEX IF NOT EXISTS idx_agent_runs_status ON agent_runs (status);
CREATE INDEX IF NOT EXISTS idx_agent_runs_started_at ON agent_runs (started_at);

CREATE TABLE IF NOT EXISTS discord_user_map (
    discord_user_tag VARCHAR(128) PRIMARY KEY,
    full_name VARCHAR(255) NOT NULL,
    updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS pm_registry (
    discord_user_id   VARCHAR(50) PRIMARY KEY,
    display_name      VARCHAR(200) NOT NULL,
    spreadsheet_id    VARCHAR(100) NOT NULL,
    spreadsheet_url   VARCHAR(500),
    gdrive_folder_id  VARCHAR(100),
    created_at        TIMESTAMP DEFAULT NOW(),
    updated_at        TIMESTAMP DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS commessa_registry (
    id                SERIAL PRIMARY KEY,
    discord_user_id   VARCHAR(50) NOT NULL
                        REFERENCES pm_registry(discord_user_id),
    commessa_id       VARCHAR(100) NOT NULL,
    jira_board_url    VARCHAR(500) DEFAULT '',
    jira_project_key  VARCHAR(50) DEFAULT '',
    sheet_gid_ore     VARCHAR(50) DEFAULT '',
    sheet_gid_budget  VARCHAR(50) DEFAULT '',
    budget_eur        NUMERIC(12,2),
    data_inizio       DATE,
    data_fine         DATE,
    created_at        TIMESTAMP DEFAULT NOW(),
    updated_at        TIMESTAMP DEFAULT NOW(),
    UNIQUE(discord_user_id, commessa_id)
);

CREATE TABLE IF NOT EXISTS tariffe (
    id                SERIAL PRIMARY KEY,
    discord_user_id   VARCHAR(50) NOT NULL
                        REFERENCES pm_registry(discord_user_id),
    nome_utente       VARCHAR(200) NOT NULL,
    tariffa_oraria    NUMERIC(8,2) NOT NULL,
    ruolo             VARCHAR(100) DEFAULT '',
    valido_dal        DATE DEFAULT CURRENT_DATE,
    created_at        TIMESTAMP DEFAULT NOW(),
    UNIQUE(discord_user_id, nome_utente, valido_dal)
);

