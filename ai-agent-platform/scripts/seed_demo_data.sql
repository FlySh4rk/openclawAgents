INSERT INTO discord_user_map (discord_user_tag, full_name, updated_at)
VALUES
    ('mrossi#1201', 'Mario Rossi', NOW()),
    ('lbianchi#2244', 'Luca Bianchi', NOW()),
    ('agialli#3377', 'Anna Gialli', NOW()),
    ('fneri#8899', 'Francesca Neri', NOW())
ON CONFLICT (discord_user_tag) DO UPDATE
SET
    full_name = EXCLUDED.full_name,
    updated_at = NOW();

-- Per aggiungere nuove commesse:
-- 1) Apri agent-time-tracking/config/project_sheet_map.yaml
-- 2) Aggiungi una nuova chiave sotto "commesse" con codice commessa e spreadsheet_id
-- 3) Mantieni il formato "COMM-YYYY-NNN" per coerenza nelle validazioni

