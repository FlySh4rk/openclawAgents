from __future__ import annotations

import datetime as dt
import os
import re
from typing import Any

import httpx
import structlog

from services.gsheets_service import (
    batch_append_rows,
    check_existing_ids,
)

logger = structlog.get_logger("tempo_service")


def extract_jira_project_key(url: str) -> str | None:
    """
    Estrae la Jira project key da URL board Jira.

    Test cases:
    - "https://co.atlassian.net/jira/software/projects/PROJ/boards/42" -> "PROJ"
    - "https://co.atlassian.net/jira/software/projects/AB123/boards/1" -> "AB123"
    - "https://invalid-url.com" -> None
    """
    match = re.search(r"/projects/([A-Z][A-Z0-9]+)/", url)
    if not match:
        return None
    return match.group(1)


async def _get_display_name(
    account_id: str,
    jira_url: str,
    auth: tuple[str, str],
    local_user_cache: dict[str, str],
) -> str:
    if account_id in local_user_cache:
        return local_user_cache[account_id]

    endpoint: str = f"{jira_url.rstrip('/')}/rest/api/3/user"
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            response: httpx.Response = await client.get(
                endpoint,
                params={"accountId": account_id},
                auth=auth,
            )
        if response.status_code >= 400:
            logger.warning(
                "jira_user_lookup_failed",
                account_id=account_id,
                status_code=response.status_code,
                body=response.text[:300],
            )
            return account_id
        payload: dict[str, Any] = response.json()
        display_name: str = str(payload.get("displayName", "")).strip() or account_id
        local_user_cache[account_id] = display_name
        return display_name
    except Exception as exc:
        logger.warning(
            "jira_user_lookup_exception",
            account_id=account_id,
            error_type=type(exc).__name__,
            error=str(exc),
        )
        return account_id


def _get_pm_spreadsheet_id(discord_user_id: str, db_conn: Any) -> str:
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
    if not row or not row[0]:
        raise ValueError("PM non registrato: usa prima /track-hours per inizializzare il file.")
    return str(row[0])


async def download_tempo_hours(
    discord_user_id: str,
    commessa_id: str,
    jira_project_key: str,
    date_from: str,
    date_to: str,
    db_conn: Any,
) -> dict[str, Any]:
    tempo_api_token: str = os.environ.get("TEMPO_API_TOKEN", "").strip()
    jira_url: str = os.environ.get("JIRA_URL", "").strip()
    jira_email: str = os.environ.get("JIRA_EMAIL", "").strip()
    jira_token: str = os.environ.get("JIRA_TOKEN", "").strip()

    if not tempo_api_token:
        raise ValueError("TEMPO_API_TOKEN mancante.")
    if not jira_url or not jira_email or not jira_token:
        raise ValueError("Configurazione Jira incompleta (JIRA_URL/JIRA_EMAIL/JIRA_TOKEN).")
    if not jira_project_key.strip():
        raise ValueError("jira_project_key mancante per import Tempo.")

    endpoint: str = "https://api.tempo.io/4/worklogs"
    headers: dict[str, str] = {
        "Authorization": f"Bearer {tempo_api_token}",
        "Accept": "application/json",
    }
    params: dict[str, Any] = {
        "project": jira_project_key,
        "from": date_from,
        "to": date_to,
        "limit": 1000,
    }

    logger.info(
        "tempo_download_started",
        discord_user_id=discord_user_id,
        commessa_id=commessa_id,
        jira_project_key=jira_project_key,
        date_from=date_from,
        date_to=date_to,
    )

    async with httpx.AsyncClient(timeout=60.0) as client:
        response: httpx.Response = await client.get(endpoint, headers=headers, params=params)

    if response.status_code == 401:
        raise ValueError("Token Tempo scaduto")
    if response.status_code >= 400:
        raise ValueError(f"Errore Tempo API ({response.status_code}): {response.text[:500]}")

    payload: dict[str, Any] = response.json()
    worklogs: list[dict[str, Any]] = payload.get("results", []) or []

    spreadsheet_id: str = _get_pm_spreadsheet_id(discord_user_id=discord_user_id, db_conn=db_conn)
    existing_ids: set[str] = check_existing_ids(spreadsheet_id=spreadsheet_id, commessa_id=commessa_id)

    rows_written: int = 0
    duplicates_skipped: int = 0
    errors: list[str] = []
    jira_auth: tuple[str, str] = (jira_email, jira_token)
    local_user_cache: dict[str, str] = {}
    rows_to_append: list[list[Any]] = []

    for worklog in worklogs:
        try:
            account_id: str = str((worklog.get("author") or {}).get("accountId", "")).strip()
            display_name: str = await _get_display_name(
                account_id=account_id,
                jira_url=jira_url,
                auth=jira_auth,
                local_user_cache=local_user_cache,
            )

            time_spent_seconds: int = int(worklog.get("timeSpentSeconds", 0) or 0)
            hours: float = round(time_spent_seconds / 3600, 2)
            if hours <= 0:
                continue

            issue_key: str = str(((worklog.get("issue") or {}).get("key")) or "")
            tempo_worklog_id: str = str(worklog.get("tempoWorklogId") or worklog.get("id") or "").strip()
            if not tempo_worklog_id:
                errors.append("Worklog senza ID univoco saltato.")
                continue

            work_date: str = str(worklog.get("startDate") or worklog.get("dateStarted") or "").strip()
            if not work_date:
                work_date = dt.date.today().isoformat()
            if len(work_date) >= 10:
                work_date = work_date[:10]

            if tempo_worklog_id in existing_ids:
                duplicates_skipped += 1
                continue

            description: str = str(worklog.get("description") or "Import da Jira Tempo").strip()
            if issue_key:
                description = f"[{issue_key}] {description}".strip()

            rows_to_append.append(
                [
                    work_date,  # A data
                    display_name,  # B nome utente
                    str(hours),  # C ore
                    description,  # D descrizione
                    "jira_tempo",  # E fonte
                    tempo_worklog_id,  # F id univoco
                    dt.datetime.now(dt.timezone.utc).isoformat(),  # G timestamp
                ]
            )
            existing_ids.add(tempo_worklog_id)
        except Exception as exc:
            logger.warning(
                "tempo_worklog_processing_failed",
                error_type=type(exc).__name__,
                error=str(exc),
            )
            errors.append(str(exc))

    if rows_to_append:
        try:
            batch_append_rows(
                spreadsheet_id=spreadsheet_id,
                commessa_id=commessa_id,
                rows=rows_to_append,
            )
            rows_written = len(rows_to_append)
        except Exception as exc:
            logger.warning(
                "tempo_batch_append_failed",
                error_type=type(exc).__name__,
                error=str(exc),
            )
            errors.append(str(exc))

    logger.info(
        "tempo_download_completed",
        discord_user_id=discord_user_id,
        commessa_id=commessa_id,
        rows_written=rows_written,
        duplicates_skipped=duplicates_skipped,
        errors_count=len(errors),
    )
    return {
        "rows_written": rows_written,
        "duplicates_skipped": duplicates_skipped,
        "errors": errors,
    }

