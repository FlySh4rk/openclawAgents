from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
from typing import Any

import structlog
from google.oauth2 import service_account
from googleapiclient.discovery import Resource, build

logger = structlog.get_logger("gsheets_service")

_SCOPES: list[str] = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive.file",
]

_SHEETS_CACHE: Resource | None = None
_DRIVE_CACHE: Resource | None = None

CONFIG_HEADERS: list[str] = [
    "Commessa",
    "Jira Board URL",
    "Jira Project Key",
    "Sheet GID ore",
    "Mese Budget",
    "Budget Mensile (€)",
    "Budget Totale (€)",
    "Data inizio",
    "Data fine prevista",
]
TARIFFE_HEADERS: list[str] = ["Nome Utente", "Tariffa €/ora", "Ruolo", "Valido dal"]
ORE_HEADERS: list[str] = [
    "Data (YYYY-MM-DD)",
    "Nome Utente",
    "Ore",
    "Descrizione Attività",
    "Fonte",
    "ID Univoco",
    "Timestamp UTC",
]
BUDGET_HISTORY_HEADERS: list[str] = [
    "Commessa",
    "Mese Budget",
    "Budget Mensile (€)",
    "Budget Totale (€)",
    "Data Inizio",
    "Data Fine Prevista",
    "Aggiornato UTC",
]


def _sheet_ref(sheet_title: str) -> str:
    escaped: str = sheet_title.replace("'", "''")
    return f"'{escaped}'"


def _ensure_budget_history_sheet(spreadsheet_id: str) -> None:
    sheets_service: Resource = _get_sheets_service()
    try:
        metadata: dict[str, Any] = sheets_service.spreadsheets().get(spreadsheetId=spreadsheet_id).execute()
        sheets: list[dict[str, Any]] = metadata.get("sheets", []) or []
        existing_titles: set[str] = {
            str((item.get("properties") or {}).get("title", "")).strip() for item in sheets
        }
        if "_budget_history" not in existing_titles:
            (
                sheets_service.spreadsheets()
                .batchUpdate(
                    spreadsheetId=spreadsheet_id,
                    body={"requests": [{"addSheet": {"properties": {"title": "_budget_history"}}}]},
                )
                .execute()
            )
        (
            sheets_service.spreadsheets()
            .values()
            .update(
                spreadsheetId=spreadsheet_id,
                range="_budget_history!A1:G1",
                valueInputOption="RAW",
                body={"values": [BUDGET_HISTORY_HEADERS]},
            )
            .execute()
        )
    except Exception as exc:
        logger.exception("ensure_budget_history_sheet_failed", error=str(exc), spreadsheet_id=spreadsheet_id)
        raise ValueError("Errore inizializzazione foglio _budget_history.") from exc


def _normalize_header(value: str) -> str:
    return value.strip().lower().replace(" ", "_")


def _value_from_row(row: list[Any], index_map: dict[str, int], *header_variants: str) -> str:
    for header in header_variants:
        idx: int | None = index_map.get(_normalize_header(header))
        if idx is not None and idx < len(row):
            return str(row[idx]).strip()
    return ""


def _same_commessa(left: str, right: str) -> bool:
    return left.strip().lower() == right.strip().lower()


def _ensure_config_schema(spreadsheet_id: str) -> None:
    sheets_service: Resource = _get_sheets_service()
    try:
        result: dict[str, Any] = (
            sheets_service.spreadsheets()
            .values()
            .get(spreadsheetId=spreadsheet_id, range="_config!A:Z")
            .execute()
        )
    except Exception as exc:
        logger.exception("ensure_config_schema_read_failed", error=str(exc), spreadsheet_id=spreadsheet_id)
        raise ValueError("Errore lettura foglio _config per migrazione schema.") from exc

    values: list[list[Any]] = result.get("values", []) or []
    if not values:
        (
            sheets_service.spreadsheets()
            .values()
            .update(
                spreadsheetId=spreadsheet_id,
                range="_config!A1:I1",
                valueInputOption="RAW",
                body={"values": [CONFIG_HEADERS]},
            )
            .execute()
        )
        return

    current_headers: list[str] = [str(item).strip() for item in values[0]]
    if current_headers[: len(CONFIG_HEADERS)] == CONFIG_HEADERS:
        return

    index_map: dict[str, int] = {_normalize_header(str(h)): i for i, h in enumerate(current_headers)}
    migrated_rows: list[list[str]] = [CONFIG_HEADERS]
    for row in values[1:]:
        commessa_id: str = _value_from_row(row, index_map, "Commessa")
        if not commessa_id:
            continue
        jira_board_url: str = _value_from_row(row, index_map, "Jira Board URL")
        jira_project_key: str = _value_from_row(row, index_map, "Jira Project Key")
        sheet_gid_ore: str = _value_from_row(row, index_map, "Sheet GID ore")
        mese_budget: str = _value_from_row(row, index_map, "Mese Budget")
        budget_mensile: str = _value_from_row(row, index_map, "Budget Mensile (€)")
        budget_totale: str = _value_from_row(row, index_map, "Budget Totale (€)", "Budget (€)")
        if not budget_mensile and budget_totale:
            budget_mensile = budget_totale
        data_inizio: str = _value_from_row(row, index_map, "Data inizio", "Data Inizio")
        data_fine_prevista: str = _value_from_row(row, index_map, "Data fine prevista", "Data Fine Prevista")
        migrated_rows.append(
            [
                commessa_id,
                jira_board_url,
                jira_project_key,
                sheet_gid_ore,
                mese_budget,
                budget_mensile,
                budget_totale,
                data_inizio,
                data_fine_prevista,
            ]
        )

    (
        sheets_service.spreadsheets()
        .values()
        .clear(spreadsheetId=spreadsheet_id, range="_config!A:Z", body={})
        .execute()
    )
    (
        sheets_service.spreadsheets()
        .values()
        .update(
            spreadsheetId=spreadsheet_id,
            range="_config!A1:I",
            valueInputOption="RAW",
            body={"values": migrated_rows},
        )
        .execute()
    )
    logger.info("config_schema_migrated", spreadsheet_id=spreadsheet_id, rows=max(len(migrated_rows) - 1, 0))


def _spreadsheet_exists(spreadsheet_id: str) -> bool:
    try:
        file_info: dict[str, Any] = (
            _get_drive_service()
            .files()
            .get(
                fileId=spreadsheet_id,
                fields="id,trashed",
                supportsAllDrives=True,
            )
            .execute()
        )
        return bool(file_info.get("id")) and not bool(file_info.get("trashed"))
    except Exception:
        return False


def _get_credentials() -> service_account.Credentials:
    raw_credentials: str = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
    if not raw_credentials:
        raise ValueError("GOOGLE_SERVICE_ACCOUNT_JSON mancante.")
    try:
        credentials_info: dict[str, Any] = json.loads(raw_credentials)
    except json.JSONDecodeError as exc:
        # Fallback robusto: alcuni parser env trasformano \n in newline reali.
        # In quel caso il JSON diventa invalido per la private_key, quindi
        # convertiamo i newline letterali in escape e riproviamo il parsing.
        normalized: str = raw_credentials.replace("\r\n", "\n").replace("\n", "\\n")
        try:
            credentials_info = json.loads(normalized)
        except json.JSONDecodeError as exc2:
            raise ValueError("GOOGLE_SERVICE_ACCOUNT_JSON non e' un JSON valido.") from exc2
    return service_account.Credentials.from_service_account_info(credentials_info, scopes=_SCOPES)


def _get_sheets_service() -> Resource:
    global _SHEETS_CACHE
    if _SHEETS_CACHE is None:
        credentials: service_account.Credentials = _get_credentials()
        _SHEETS_CACHE = build("sheets", "v4", credentials=credentials, cache_discovery=False)
    return _SHEETS_CACHE


def _get_drive_service() -> Resource:
    global _DRIVE_CACHE
    if _DRIVE_CACHE is None:
        credentials: service_account.Credentials = _get_credentials()
        _DRIVE_CACHE = build("drive", "v3", credentials=credentials, cache_discovery=False)
    return _DRIVE_CACHE


def create_pm_spreadsheet(display_name: str) -> dict[str, str]:
    folder_id: str = os.environ.get("GDRIVE_TEAM_FOLDER_ID", "").strip()
    if not folder_id:
        raise ValueError("GDRIVE_TEAM_FOLDER_ID mancante.")

    now_year: int = dt.datetime.now(dt.timezone.utc).year
    safe_display_name: str = "".join(ch if ch.isalnum() or ch in {"_", "-", " "} else "_" for ch in display_name).strip()
    spreadsheet_name: str = f"TimeTracking_{safe_display_name}_{now_year}"

    drive_service: Resource = _get_drive_service()
    sheets_service: Resource = _get_sheets_service()

    try:
        file_metadata: dict[str, Any] = {
            "name": spreadsheet_name,
            "mimeType": "application/vnd.google-apps.spreadsheet",
            "parents": [folder_id],
        }
        create_response: dict[str, Any] = (
            drive_service.files()
            .create(
                body=file_metadata,
                fields="id,webViewLink",
                supportsAllDrives=True,
            )
            .execute()
        )
        spreadsheet_id: str = str(create_response.get("id", "")).strip()
        spreadsheet_url: str = str(create_response.get("webViewLink", "")).strip()
        if not spreadsheet_id:
            raise ValueError("Google Drive non ha restituito spreadsheet_id.")
    except Exception as exc:
        logger.exception("create_pm_spreadsheet_drive_failed", error=str(exc), display_name=display_name)
        raise ValueError("Errore durante la creazione del file Google Sheets.") from exc

    try:
        spreadsheet_meta: dict[str, Any] = (
            sheets_service.spreadsheets()
            .get(spreadsheetId=spreadsheet_id)
            .execute()
        )
        first_sheet_id: int = int((spreadsheet_meta.get("sheets") or [{}])[0].get("properties", {}).get("sheetId", 0))

        batch_requests: list[dict[str, Any]] = [
            {
                "updateSheetProperties": {
                    "properties": {"sheetId": first_sheet_id, "title": "_config"},
                    "fields": "title",
                }
            },
            {"addSheet": {"properties": {"title": "_tariffe"}}},
            {"addSheet": {"properties": {"title": "_budget_history"}}},
        ]
        (
            sheets_service.spreadsheets()
            .batchUpdate(
                spreadsheetId=spreadsheet_id,
                body={"requests": batch_requests},
            )
            .execute()
        )
        (
            sheets_service.spreadsheets()
            .values()
            .update(
                spreadsheetId=spreadsheet_id,
                range="_config!A1:I1",
                valueInputOption="RAW",
                body={"values": [CONFIG_HEADERS]},
            )
            .execute()
        )
        (
            sheets_service.spreadsheets()
            .values()
            .update(
                spreadsheetId=spreadsheet_id,
                range="_tariffe!A1:D1",
                valueInputOption="RAW",
                body={"values": [TARIFFE_HEADERS]},
            )
            .execute()
        )
        (
            sheets_service.spreadsheets()
            .values()
            .update(
                spreadsheetId=spreadsheet_id,
                range="_budget_history!A1:G1",
                valueInputOption="RAW",
                body={"values": [BUDGET_HISTORY_HEADERS]},
            )
            .execute()
        )
    except Exception as exc:
        logger.exception("create_pm_spreadsheet_setup_failed", error=str(exc), spreadsheet_id=spreadsheet_id)
        raise ValueError("Errore durante la configurazione iniziale del Google Sheets.") from exc

    final_url: str = spreadsheet_url or f"https://docs.google.com/spreadsheets/d/{spreadsheet_id}"
    return {"spreadsheet_id": spreadsheet_id, "spreadsheet_url": final_url}


def get_spreadsheet_id_for_project_code(project_code: str) -> str:
    """
    Compat layer legacy (pre-Fase 5).
    In assenza di mapping statico, usa DEMO_SPREADSHEET_ID se presente.
    """
    spreadsheet_id: str = os.environ.get("DEMO_SPREADSHEET_ID", "").strip()
    if spreadsheet_id:
        return spreadsheet_id
    raise ValueError(
        f"Commessa {project_code} non risolvibile senza registry PM. "
        "Usa il nuovo flusso con discord_user_id/display_name."
    )


def get_or_create_pm_file(discord_user_id: str, display_name: str, db_conn: Any) -> str:
    existing_spreadsheet_id: str | None = None
    with db_conn.cursor() as cursor:
        cursor.execute(
            """
            SELECT spreadsheet_id
            FROM pm_registry
            WHERE discord_user_id = %s
            """,
            (discord_user_id,),
        )
        row: tuple[Any, ...] | None = cursor.fetchone()
        if row and row[0]:
            candidate_id: str = str(row[0]).strip()
            if candidate_id and _spreadsheet_exists(candidate_id):
                _ensure_config_schema(candidate_id)
                _ensure_budget_history_sheet(candidate_id)
                return candidate_id
            existing_spreadsheet_id = candidate_id
            logger.warning(
                "pm_spreadsheet_missing_recreate",
                discord_user_id=discord_user_id,
                spreadsheet_id=candidate_id,
            )

    created: dict[str, str] = create_pm_spreadsheet(display_name)
    spreadsheet_id: str = created["spreadsheet_id"]
    spreadsheet_url: str = created["spreadsheet_url"]
    folder_id: str = os.environ.get("GDRIVE_TEAM_FOLDER_ID", "").strip()

    with db_conn.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO pm_registry (
                discord_user_id, display_name, spreadsheet_id, spreadsheet_url, gdrive_folder_id, created_at, updated_at
            )
            VALUES (%s, %s, %s, %s, %s, NOW(), NOW())
            ON CONFLICT (discord_user_id) DO UPDATE SET
                display_name = EXCLUDED.display_name,
                spreadsheet_id = EXCLUDED.spreadsheet_id,
                spreadsheet_url = EXCLUDED.spreadsheet_url,
                gdrive_folder_id = EXCLUDED.gdrive_folder_id,
                updated_at = NOW()
            """,
            (discord_user_id, display_name, spreadsheet_id, spreadsheet_url, folder_id),
        )
    db_conn.commit()

    # Se il vecchio file e' stato eliminato, riallinea le commesse gia' presenti su DB
    # creando i relativi sheet nel nuovo spreadsheet e popolando il foglio _config.
    if existing_spreadsheet_id:
        with db_conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT commessa_id, jira_board_url, jira_project_key
                FROM commessa_registry
                WHERE discord_user_id = %s
                ORDER BY commessa_id
                """,
                (discord_user_id,),
            )
            rows: list[tuple[Any, ...]] = cursor.fetchall() or []
        for commessa_row in rows:
            commessa_id: str = str(commessa_row[0] or "").strip()
            jira_board_url: str = str(commessa_row[1] or "").strip()
            jira_project_key: str = str(commessa_row[2] or "").strip()
            if not commessa_id:
                continue
            try:
                register_commessa(
                    spreadsheet_id=spreadsheet_id,
                    commessa_id=commessa_id,
                    jira_board_url=jira_board_url,
                    jira_project_key=jira_project_key,
                    db_conn=db_conn,
                )
            except Exception as exc:
                logger.warning(
                    "pm_spreadsheet_recreate_commessa_sync_failed",
                    discord_user_id=discord_user_id,
                    commessa_id=commessa_id,
                    error=str(exc),
                )

    return spreadsheet_id


def get_commessa_config(spreadsheet_id: str, commessa_id: str) -> dict[str, str] | None:
    sheets_service: Resource = _get_sheets_service()
    try:
        result: dict[str, Any] = (
            sheets_service.spreadsheets()
            .values()
            .get(spreadsheetId=spreadsheet_id, range="_config!A:I")
            .execute()
        )
    except Exception as exc:
        logger.exception("get_commessa_config_failed", error=str(exc), commessa_id=commessa_id)
        raise ValueError("Errore lettura configurazione commessa dal foglio _config.") from exc

    values: list[list[Any]] = result.get("values", []) or []
    for row in values[1:]:
        if not row:
            continue
        if not _same_commessa(str(row[0]), commessa_id):
            continue
        padded: list[str] = [str(item) for item in row] + [""] * (9 - len(row))
        return {
            "commessa_id": padded[0],
            "jira_board_url": padded[1],
            "jira_project_key": padded[2],
            "sheet_gid_ore": padded[3],
            "mese_budget": padded[4],
            "budget_mensile_eur": padded[5],
            "budget_totale_eur": padded[6],
            "data_inizio": padded[7],
            "data_fine_prevista": padded[8],
        }
    return None


def register_commessa(
    spreadsheet_id: str,
    commessa_id: str,
    jira_board_url: str,
    jira_project_key: str,
    db_conn: Any,
) -> dict[str, str]:
    sheets_service: Resource = _get_sheets_service()
    _ensure_config_schema(spreadsheet_id)
    try:
        batch_response: dict[str, Any] = (
            sheets_service.spreadsheets()
            .batchUpdate(
                spreadsheetId=spreadsheet_id,
                body={
                    "requests": [
                        {"addSheet": {"properties": {"title": commessa_id}}},
                    ]
                },
            )
            .execute()
        )
        replies: list[dict[str, Any]] = batch_response.get("replies", []) or []
        sheet_gid_ore: str = str(
            ((replies[0].get("addSheet") or {}).get("properties") or {}).get("sheetId", "")
        )
        sheet_gid_budget: str = ""
    except Exception as exc:
        logger.exception("register_commessa_add_sheets_failed", error=str(exc), commessa_id=commessa_id)
        raise ValueError(f"Errore creazione fogli per commessa {commessa_id}.") from exc

    try:
        (
            sheets_service.spreadsheets()
            .values()
            .update(
                spreadsheetId=spreadsheet_id,
                range=f"{_sheet_ref(commessa_id)}!A1:G1",
                valueInputOption="RAW",
                body={"values": [ORE_HEADERS]},
            )
            .execute()
        )
    except Exception as exc:
        logger.exception("register_commessa_headers_failed", error=str(exc), commessa_id=commessa_id)
        raise ValueError(f"Errore inizializzazione header per commessa {commessa_id}.") from exc

    config_values: list[list[Any]] = (
        sheets_service.spreadsheets()
        .values()
        .get(spreadsheetId=spreadsheet_id, range="_config!A:I")
        .execute()
        .get("values", [])
        or []
    )
    target_row_index: int | None = None
    for idx, row in enumerate(config_values[1:], start=2):
        if row and _same_commessa(str(row[0]), commessa_id):
            target_row_index = idx
            break
    row_values: list[str] = [
        commessa_id,
        jira_board_url,
        jira_project_key,
        sheet_gid_ore,
        "",
        "",
        "",
        "",
        "",
    ]
    target_range: str = f"_config!A{target_row_index}:I{target_row_index}" if target_row_index else "_config!A:I"
    (
        sheets_service.spreadsheets()
        .values()
        .append(
            spreadsheetId=spreadsheet_id,
            range="_config!A:I",
            valueInputOption="RAW",
            body={"values": [row_values]},
        )
        .execute()
        if target_row_index is None
        else sheets_service.spreadsheets()
        .values()
        .update(
            spreadsheetId=spreadsheet_id,
            range=target_range,
            valueInputOption="RAW",
            body={"values": [row_values]},
        )
        .execute()
    )

    with db_conn.cursor() as cursor:
        cursor.execute(
            """
            SELECT discord_user_id
            FROM pm_registry
            WHERE spreadsheet_id = %s
            """,
            (spreadsheet_id,),
        )
        owner_row: tuple[Any, ...] | None = cursor.fetchone()
        if not owner_row or not owner_row[0]:
            raise ValueError("Owner PM non trovato per lo spreadsheet specificato.")
        discord_user_id: str = str(owner_row[0])

        cursor.execute(
            """
            INSERT INTO commessa_registry (
                discord_user_id, commessa_id, jira_board_url, jira_project_key,
                sheet_gid_ore, sheet_gid_budget, created_at, updated_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, NOW(), NOW())
            ON CONFLICT (discord_user_id, commessa_id) DO UPDATE SET
                jira_board_url = EXCLUDED.jira_board_url,
                jira_project_key = EXCLUDED.jira_project_key,
                sheet_gid_ore = EXCLUDED.sheet_gid_ore,
                sheet_gid_budget = EXCLUDED.sheet_gid_budget,
                updated_at = NOW()
            """,
            (discord_user_id, commessa_id, jira_board_url, jira_project_key, sheet_gid_ore, sheet_gid_budget),
        )
    db_conn.commit()
    return {"sheet_gid_ore": sheet_gid_ore, "sheet_gid_budget": sheet_gid_budget}


def write_time_entry(
    discord_user_id: str,
    display_name: str,
    commessa_id: str,
    date: str,
    hours: float,
    description: str,
    note: str,
    db_conn: Any,
) -> dict[str, str]:
    spreadsheet_id: str = get_or_create_pm_file(discord_user_id, display_name, db_conn)
    spreadsheet_url: str = f"https://docs.google.com/spreadsheets/d/{spreadsheet_id}"

    with db_conn.cursor() as cursor:
        cursor.execute(
            """
            SELECT 1
            FROM commessa_registry
            WHERE discord_user_id = %s AND LOWER(commessa_id) = LOWER(%s)
            """,
            (discord_user_id, commessa_id),
        )
        exists: tuple[Any, ...] | None = cursor.fetchone()
    if not exists:
        return {"status": "unknown_commessa", "spreadsheet_url": spreadsheet_url}

    merged_description: str = description.strip()
    if note.strip():
        merged_description = f"{merged_description} | Nota: {note.strip()}"

    unique_source: str = f"{discord_user_id}|{date}|{commessa_id}|{str(hours)}|{merged_description[:30]}"
    unique_id: str = hashlib.sha256(unique_source.encode("utf-8")).hexdigest()[:16]

    row: list[str] = [
        date,
        display_name,
        str(hours),
        merged_description,
        "discord",
        unique_id,
        dt.datetime.now(dt.timezone.utc).isoformat(),
    ]
    try:
        (
            _get_sheets_service()
            .spreadsheets()
            .values()
            .append(
                spreadsheetId=spreadsheet_id,
                range=f"{_sheet_ref(commessa_id)}!A:G",
                valueInputOption="USER_ENTERED",
                body={"values": [row]},
            )
            .execute()
        )
    except Exception as exc:
        logger.exception("write_time_entry_failed", error=str(exc), commessa_id=commessa_id)
        raise ValueError("Errore scrittura ore su Google Sheets.") from exc

    return {"status": "written", "spreadsheet_url": spreadsheet_url}


def register_commessa_and_write(
    discord_user_id: str,
    display_name: str,
    commessa_id: str,
    jira_board_url: str,
    jira_project_key: str,
    pending_entry: dict[str, Any],
    db_conn: Any,
) -> dict[str, str]:
    spreadsheet_id: str = get_or_create_pm_file(discord_user_id, display_name, db_conn)
    register_commessa(
        spreadsheet_id=spreadsheet_id,
        commessa_id=commessa_id,
        jira_board_url=jira_board_url,
        jira_project_key=jira_project_key,
        db_conn=db_conn,
    )
    return write_time_entry(
        discord_user_id=discord_user_id,
        display_name=display_name,
        commessa_id=commessa_id,
        date=str(pending_entry.get("date", "")),
        hours=float(pending_entry.get("hours", 0)),
        description=str(pending_entry.get("description", "")),
        note=str(pending_entry.get("note", "")),
        db_conn=db_conn,
    )


def read_ore_commessa(
    spreadsheet_id: str,
    commessa_id: str,
    date_from: str | None = None,
    date_to: str | None = None,
    utente: str | None = None,
) -> list[dict[str, Any]]:
    try:
        result: dict[str, Any] = (
            _get_sheets_service()
            .spreadsheets()
            .values()
            .get(spreadsheetId=spreadsheet_id, range=f"{_sheet_ref(commessa_id)}!A:G")
            .execute()
        )
    except Exception as exc:
        logger.exception("read_ore_commessa_failed", error=str(exc), commessa_id=commessa_id)
        raise ValueError(f"Errore lettura foglio {commessa_id}.") from exc

    values: list[list[Any]] = result.get("values", []) or []
    parsed_from: dt.date | None = dt.datetime.strptime(date_from, "%Y-%m-%d").date() if date_from else None
    parsed_to: dt.date | None = dt.datetime.strptime(date_to, "%Y-%m-%d").date() if date_to else None
    user_filter: str | None = utente.strip() if utente else None

    out: list[dict[str, Any]] = []
    for row in values[1:]:
        if len(row) < 5:
            continue
        row_date_str: str = str(row[0]).strip()
        row_user: str = str(row[1]).strip()
        try:
            row_date: dt.date = dt.datetime.strptime(row_date_str, "%Y-%m-%d").date()
            row_hours: float = float(str(row[2]).replace(",", "."))
        except (ValueError, TypeError):
            continue
        if parsed_from and row_date < parsed_from:
            continue
        if parsed_to and row_date > parsed_to:
            continue
        if user_filter and row_user != user_filter:
            continue
        out.append(
            {
                "data": row_date_str,
                "utente": row_user,
                "ore": row_hours,
                "descrizione": str(row[3]) if len(row) > 3 else "",
                "fonte": str(row[4]) if len(row) > 4 else "",
            }
        )
    return out


def read_tariffe(spreadsheet_id: str, utenti: list[str] | None = None) -> dict[str, dict[str, Any]]:
    try:
        result: dict[str, Any] = (
            _get_sheets_service()
            .spreadsheets()
            .values()
            .get(spreadsheetId=spreadsheet_id, range="_tariffe!A:D")
            .execute()
        )
    except Exception as exc:
        logger.exception("read_tariffe_failed", error=str(exc), spreadsheet_id=spreadsheet_id)
        raise ValueError("Errore lettura foglio _tariffe.") from exc

    allowed: set[str] | None = set(utenti) if utenti else None
    values: list[list[Any]] = result.get("values", []) or []
    out: dict[str, dict[str, Any]] = {}
    for row in values[1:]:
        if len(row) < 2:
            continue
        nome_utente: str = str(row[0]).strip()
        if not nome_utente:
            continue
        if allowed is not None and nome_utente not in allowed:
            continue
        try:
            tariffa: float = float(str(row[1]).replace(",", "."))
        except ValueError:
            continue
        ruolo: str = str(row[2]).strip() if len(row) > 2 else ""
        out[nome_utente] = {"tariffa": tariffa, "ruolo": ruolo}
    return out


def write_budget(
    spreadsheet_id: str,
    commessa_id: str,
    budget_eur: float,
    data_inizio: str,
    data_fine: str,
) -> None:
    current_month: str = dt.date.today().strftime("%Y-%m")
    write_budget_for_month(
        spreadsheet_id=spreadsheet_id,
        commessa_id=commessa_id,
        mese_budget=current_month,
        budget_mensile_eur=float(budget_eur),
        budget_totale_eur=float(budget_eur),
        data_inizio=data_inizio,
        data_fine=data_fine,
    )


def write_budget_for_month(
    spreadsheet_id: str,
    commessa_id: str,
    mese_budget: str,
    budget_mensile_eur: float,
    budget_totale_eur: float,
    data_inizio: str,
    data_fine: str,
) -> None:
    sheets_service: Resource = _get_sheets_service()
    try:
        _ensure_config_schema(spreadsheet_id)
        _ensure_budget_history_sheet(spreadsheet_id)
        budget_mensile: float = float(budget_mensile_eur)
        budget_totale: float = float(budget_totale_eur)
        config_values: list[list[Any]] = (
            sheets_service.spreadsheets()
            .values()
            .get(spreadsheetId=spreadsheet_id, range="_config!A:I")
            .execute()
            .get("values", [])
            or []
        )
        for idx, row in enumerate(config_values[1:], start=2):
            if row and _same_commessa(str(row[0]), commessa_id):
                (
                    sheets_service.spreadsheets()
                    .values()
                    .update(
                        spreadsheetId=spreadsheet_id,
                        range=f"_config!E{idx}:I{idx}",
                        valueInputOption="USER_ENTERED",
                        body={"values": [[mese_budget, budget_mensile, budget_totale, data_inizio, data_fine]]},
                    )
                    .execute()
                )
                break
        history_result: dict[str, Any] = (
            sheets_service.spreadsheets()
            .values()
            .get(spreadsheetId=spreadsheet_id, range="_budget_history!A:G")
            .execute()
        )
        history_values: list[list[Any]] = history_result.get("values", []) or []
        target_history_row: int | None = None
        for idx, row in enumerate(history_values[1:], start=2):
            row_commessa: str = str(row[0]).strip() if len(row) > 0 else ""
            row_mese: str = str(row[1]).strip() if len(row) > 1 else ""
            if _same_commessa(row_commessa, commessa_id) and row_mese == mese_budget:
                target_history_row = idx
                break
        history_row: list[Any] = [
            commessa_id,
            mese_budget,
            budget_mensile,
            budget_totale,
            data_inizio,
            data_fine,
            dt.datetime.now(dt.timezone.utc).isoformat(),
        ]
        if target_history_row is None:
            (
                sheets_service.spreadsheets()
                .values()
                .append(
                    spreadsheetId=spreadsheet_id,
                    range="_budget_history!A:G",
                    valueInputOption="USER_ENTERED",
                    body={"values": [history_row]},
                )
                .execute()
            )
        else:
            (
                sheets_service.spreadsheets()
                .values()
                .update(
                    spreadsheetId=spreadsheet_id,
                    range=f"_budget_history!A{target_history_row}:G{target_history_row}",
                    valueInputOption="USER_ENTERED",
                    body={"values": [history_row]},
                )
                .execute()
            )
    except Exception as exc:
        logger.exception(
            "write_budget_for_month_failed",
            error=str(exc),
            commessa_id=commessa_id,
            mese_budget=mese_budget,
        )
        raise ValueError("Errore aggiornamento budget su Google Sheets.") from exc


def read_budget_history(
    spreadsheet_id: str,
    commessa_id: str,
    anno: int | None = None,
) -> list[dict[str, Any]]:
    try:
        result: dict[str, Any] = (
            _get_sheets_service()
            .spreadsheets()
            .values()
            .get(spreadsheetId=spreadsheet_id, range="_budget_history!A:G")
            .execute()
        )
    except Exception as exc:
        logger.exception("read_budget_history_failed", error=str(exc), commessa_id=commessa_id)
        raise ValueError("Errore lettura storico budget su Google Sheets.") from exc

    values: list[list[Any]] = result.get("values", []) or []
    out: list[dict[str, Any]] = []
    for row in values[1:]:
        if not row:
            continue
        row_commessa: str = str(row[0]).strip() if len(row) > 0 else ""
        if not _same_commessa(row_commessa, commessa_id):
            continue
        mese: str = str(row[1]).strip() if len(row) > 1 else ""
        if anno is not None and not mese.startswith(f"{anno:04d}-"):
            continue
        try:
            budget_mensile: float = float(str(row[2]).replace(",", ".")) if len(row) > 2 else 0.0
        except ValueError:
            budget_mensile = 0.0
        try:
            budget_totale: float = float(str(row[3]).replace(",", ".")) if len(row) > 3 else 0.0
        except ValueError:
            budget_totale = 0.0
        out.append(
            {
                "commessa_id": row_commessa,
                "mese_budget": mese,
                "budget_mensile_eur": budget_mensile,
                "budget_totale_eur": budget_totale,
                "data_inizio": str(row[4]) if len(row) > 4 else "",
                "data_fine_prevista": str(row[5]) if len(row) > 5 else "",
                "updated_at": str(row[6]) if len(row) > 6 else "",
            }
        )
    out.sort(key=lambda item: str(item.get("mese_budget", "")))
    return out


def write_tariffa(spreadsheet_id: str, nome_utente: str, tariffa: float, ruolo: str = "") -> None:
    sheets_service: Resource = _get_sheets_service()
    today: str = dt.date.today().isoformat()
    try:
        result: dict[str, Any] = (
            sheets_service.spreadsheets()
            .values()
            .get(spreadsheetId=spreadsheet_id, range="_tariffe!A:D")
            .execute()
        )
        values: list[list[Any]] = result.get("values", []) or []
        target_row: int | None = None
        for idx, row in enumerate(values[1:], start=2):
            if row and str(row[0]).strip() == nome_utente:
                target_row = idx
                break
        row_values: list[Any] = [nome_utente, tariffa, ruolo, today]
        if target_row:
            (
                sheets_service.spreadsheets()
                .values()
                .update(
                    spreadsheetId=spreadsheet_id,
                    range=f"_tariffe!A{target_row}:D{target_row}",
                    valueInputOption="USER_ENTERED",
                    body={"values": [row_values]},
                )
                .execute()
            )
        else:
            (
                sheets_service.spreadsheets()
                .values()
                .append(
                    spreadsheetId=spreadsheet_id,
                    range="_tariffe!A:D",
                    valueInputOption="USER_ENTERED",
                    body={"values": [row_values]},
                )
                .execute()
            )
    except Exception as exc:
        logger.exception("write_tariffa_failed", error=str(exc), nome_utente=nome_utente)
        raise ValueError("Errore aggiornamento tariffa su Google Sheets.") from exc


def check_existing_ids(spreadsheet_id: str, commessa_id: str) -> set[str]:
    try:
        result: dict[str, Any] = (
            _get_sheets_service()
            .spreadsheets()
            .values()
            .get(spreadsheetId=spreadsheet_id, range=f"{_sheet_ref(commessa_id)}!F:F")
            .execute()
        )
    except Exception as exc:
        logger.exception("check_existing_ids_failed", error=str(exc), commessa_id=commessa_id)
        raise ValueError(f"Errore lettura ID esistenti per {commessa_id}.") from exc

    values: list[list[Any]] = result.get("values", []) or []
    out: set[str] = set()
    for row in values[1:]:
        if not row:
            continue
        id_value: str = str(row[0]).strip()
        if id_value:
            out.add(id_value)
    return out


def get_existing_unique_ids(spreadsheet_id: str) -> set[str]:
    """
    Compat layer legacy (pre-Fase 3).
    Legge una colonna ID da tab legacy GSHEETS_HOURS_TAB.
    """
    tab_name: str = os.environ.get("GSHEETS_HOURS_TAB", "Ore").strip() or "Ore"
    try:
        result: dict[str, Any] = (
            _get_sheets_service()
            .spreadsheets()
            .values()
            .get(spreadsheetId=spreadsheet_id, range=f"{tab_name}!H:H")
            .execute()
        )
        values: list[list[Any]] = result.get("values", []) or []
        out: set[str] = set()
        for row in values[1:]:
            if not row:
                continue
            id_value: str = str(row[0]).strip()
            if id_value:
                out.add(id_value)
        return out
    except Exception as exc:
        logger.warning(
            "get_existing_unique_ids_legacy_failed",
            error=str(exc),
            spreadsheet_id=spreadsheet_id,
            tab_name=tab_name,
        )
        return set()


def batch_append_rows(spreadsheet_id: str, commessa_id: str, rows: list[list[Any]]) -> None:
    if not rows:
        return
    try:
        (
            _get_sheets_service()
            .spreadsheets()
            .values()
            .append(
                spreadsheetId=spreadsheet_id,
                range=f"{_sheet_ref(commessa_id)}!A:G",
                valueInputOption="USER_ENTERED",
                body={"values": rows},
            )
            .execute()
        )
    except Exception as exc:
        logger.exception("batch_append_rows_failed", error=str(exc), commessa_id=commessa_id, count=len(rows))
        raise ValueError("Errore scrittura batch su Google Sheets.") from exc

