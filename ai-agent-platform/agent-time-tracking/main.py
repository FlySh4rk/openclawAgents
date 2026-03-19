from __future__ import annotations

import asyncio
import json
import os
from typing import Any, Literal

import psycopg2
import redis.asyncio as redis
import structlog
import uvicorn
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field, ValidationError

from services.gsheets_service import (
    _get_sheets_service,
    get_or_create_pm_file,
    register_commessa_and_write,
    write_time_entry,
)
from services.tempo_service import download_tempo_hours, extract_jira_project_key
from services.validation import validate_track_hours
from ask_agent import AskAgent, OpenClawClient

logger = structlog.get_logger("agent_time_tracking")

app = FastAPI(title="Agent Time Tracking", version="1.0")
ASK_SESSION_TTL_SECONDS: int = 300


async def _publish_agent_event(msg: str) -> None:
    payload: dict[str, str] = {
        "agent": "agent-time-tracking",
        "msg": msg,
    }
    client: redis.Redis = await _get_redis_client()
    try:
        await client.publish("agent:events", json.dumps(payload, ensure_ascii=False))
    except Exception as exc:
        logger.warning("publish_agent_event_failed", error=str(exc), msg=msg)
    finally:
        await client.close()


class TrackHoursRequest(BaseModel):
    action: Literal["track_hours"]
    discord_user_id: str = Field(min_length=1, max_length=50)
    display_name: str = Field(min_length=1, max_length=200)
    commessa_id: str = Field(min_length=1, max_length=50)
    date: str = Field(min_length=10, max_length=10)
    hours: float
    description: str = Field(default="", max_length=500)
    note: str = Field(default="", max_length=200)


class RegisterCommessaRequest(BaseModel):
    action: Literal["register_commessa"]
    discord_user_id: str = Field(min_length=1, max_length=50)
    display_name: str = Field(min_length=1, max_length=200)
    commessa_id: str = Field(min_length=1, max_length=50)
    jira_board_url: str = Field(default="", max_length=500)
    jira_project_key: str = Field(default="", max_length=50)
    pending_entry: dict[str, Any]


class DownloadTempoRequest(BaseModel):
    action: Literal["download_tempo"]
    discord_user_id: str = Field(min_length=1, max_length=50)
    commessa_id: str = Field(min_length=1, max_length=50)
    date_from: str = Field(min_length=10, max_length=10)
    date_to: str = Field(min_length=10, max_length=10)


class SetJiraBoardRequest(BaseModel):
    action: Literal["set_jira_board"]
    discord_user_id: str = Field(min_length=1, max_length=50)
    display_name: str = Field(min_length=1, max_length=200)
    commessa_id: str = Field(min_length=1, max_length=50)
    jira_url: str = Field(min_length=1, max_length=500)


class AskRequest(BaseModel):
    action: Literal["ask"]
    discord_user_id: str = Field(min_length=1, max_length=50)
    display_name: str = Field(min_length=1, max_length=200)
    question: str = Field(min_length=1, max_length=2000)
    session_id: str | None = None


def _get_db_conn() -> Any:
    database_url: str = os.environ.get("DATABASE_URL", "").strip()
    if not database_url:
        raise ValueError("DATABASE_URL mancante.")
    return psycopg2.connect(database_url)


def _write_time_entry_sync(
    discord_user_id: str,
    display_name: str,
    commessa_id: str,
    date: str,
    hours: float,
    description: str,
    note: str,
) -> dict[str, Any]:
    conn = _get_db_conn()
    try:
        return write_time_entry(
            discord_user_id=discord_user_id,
            display_name=display_name,
            commessa_id=commessa_id,
            date=date,
            hours=hours,
            description=description,
            note=note,
            db_conn=conn,
        )
    finally:
        conn.close()


def _parse_action_payload(payload: dict[str, Any]) -> BaseModel:
    action: str = str(payload.get("action", "")).strip()
    model_map: dict[str, type[BaseModel]] = {
        "track_hours": TrackHoursRequest,
        "register_commessa": RegisterCommessaRequest,
        "download_tempo": DownloadTempoRequest,
        "set_jira_board": SetJiraBoardRequest,
        "ask": AskRequest,
    }
    model_cls: type[BaseModel] | None = model_map.get(action)
    if model_cls is None:
        raise HTTPException(status_code=400, detail=f"Azione non supportata: {action}")
    try:
        return model_cls.model_validate(payload)
    except ValidationError as exc:
        raise HTTPException(status_code=400, detail=f"Payload non valido per action '{action}'.") from exc


async def _get_redis_client() -> redis.Redis:
    redis_url: str = os.environ.get("REDIS_URL", "redis://redis:6379/0").strip()
    return redis.from_url(redis_url, decode_responses=True)


async def _load_ask_session(discord_user_id: str) -> dict[str, Any]:
    key: str = f"ask_session:{discord_user_id}"
    client: redis.Redis = await _get_redis_client()
    try:
        raw: str | None = await client.get(key)
        if not raw:
            return {"messages": [], "awaiting_confirmation": False, "pending_tool_call": None}
        parsed: dict[str, Any] = json.loads(raw)
        parsed.setdefault("messages", [])
        parsed.setdefault("awaiting_confirmation", False)
        parsed.setdefault("pending_tool_call", None)
        return parsed
    finally:
        await client.close()


async def _save_ask_session(discord_user_id: str, session_payload: dict[str, Any]) -> None:
    key: str = f"ask_session:{discord_user_id}"
    client: redis.Redis = await _get_redis_client()
    try:
        await client.setex(key, ASK_SESSION_TTL_SECONDS, json.dumps(session_payload, ensure_ascii=False))
    finally:
        await client.close()


async def _clear_ask_session(discord_user_id: str) -> None:
    key: str = f"ask_session:{discord_user_id}"
    client: redis.Redis = await _get_redis_client()
    try:
        await client.delete(key)
    finally:
        await client.close()


def _load_pm_and_commessa(discord_user_id: str, commessa_id: str, db_conn: Any) -> tuple[str, str]:
    with db_conn.cursor() as cursor:
        cursor.execute(
            """
            SELECT spreadsheet_id
            FROM pm_registry
            WHERE discord_user_id = %s
            """,
            (discord_user_id,),
        )
        pm_row: tuple[Any, ...] | None = cursor.fetchone()
        if not pm_row or not pm_row[0]:
            raise ValueError("PM non registrato: usa prima /track-hours per inizializzare il file.")
        spreadsheet_id: str = str(pm_row[0])

        cursor.execute(
            """
            SELECT commessa_id, jira_project_key
            FROM commessa_registry
            WHERE discord_user_id = %s AND LOWER(commessa_id) = LOWER(%s)
            ORDER BY updated_at DESC
            LIMIT 1
            """,
            (discord_user_id, commessa_id),
        )
        commessa_row: tuple[Any, ...] | None = cursor.fetchone()
        if not commessa_row:
            raise ValueError("Commessa non registrata — usa prima /track-hours")
        jira_project_key: str = str(commessa_row[1] or "").strip()
    return spreadsheet_id, jira_project_key


def _update_config_jira_fields(spreadsheet_id: str, commessa_id: str, jira_url: str, jira_project_key: str) -> None:
    sheets_service = _get_sheets_service()
    values: list[list[Any]] = (
        sheets_service.spreadsheets()
        .values()
        .get(spreadsheetId=spreadsheet_id, range="_config!A:I")
        .execute()
        .get("values", [])
        or []
    )
    target_row: int | None = None
    for idx, row in enumerate(values[1:], start=2):
        if row and str(row[0]).strip().lower() == commessa_id.strip().lower():
            target_row = idx
            break
    if target_row is None:
        raise ValueError(f"Commessa {commessa_id} non trovata nel foglio _config.")
    (
        sheets_service.spreadsheets()
        .values()
        .update(
            spreadsheetId=spreadsheet_id,
            range=f"_config!B{target_row}:C{target_row}",
            valueInputOption="USER_ENTERED",
            body={"values": [[jira_url, jira_project_key]]},
        )
        .execute()
    )


@app.get("/health")
async def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "actions": ["track_hours", "register_commessa", "download_tempo", "set_jira_board", "ask"],
    }


@app.post("/run")
async def run_action(request: dict[str, Any]) -> dict[str, Any]:
    parsed: BaseModel = _parse_action_payload(request)
    action: str = str(getattr(parsed, "action"))
    logger.info("run_action_received", action=action)

    if action == "track_hours":
        req: TrackHoursRequest = parsed  # type: ignore[assignment]
        validation_result: dict[str, Any] = validate_track_hours(
            date=req.date,
            hours=req.hours,
            commessa_id=req.commessa_id,
        )
        if not bool(validation_result.get("valid")):
            error_message: str = str(validation_result.get("error") or "Validazione fallita.")
            raise HTTPException(status_code=400, detail=error_message)

        try:
            write_result: dict[str, Any] = await asyncio.to_thread(
                _write_time_entry_sync,
                req.discord_user_id,
                req.display_name,
                req.commessa_id,
                req.date,
                req.hours,
                req.description,
                req.note,
            )
            response: dict[str, Any] = {
                "status": str(write_result.get("status", "ok")),
                "action": action,
                "result": write_result,
            }
            await _publish_agent_event(
                f"Ore tracciate: commessa {req.commessa_id}, data {req.date}, ore {req.hours}"
            )
            logger.info("track_hours_completed", discord_user_id=req.discord_user_id, commessa_id=req.commessa_id)
            return response
        except ValueError as exc:
            logger.warning("track_hours_validation_or_business_error", error=str(exc))
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            logger.exception(
                "track_hours_failed",
                error_type=type(exc).__name__,
                error=str(exc),
            )
            raise HTTPException(status_code=500, detail="Errore interno durante traccia ore.") from exc

    if action == "register_commessa":
        req = parsed  # type: ignore[assignment]
        try:
            conn = _get_db_conn()
            try:
                spreadsheet_id: str = get_or_create_pm_file(req.discord_user_id, req.display_name, conn)
                result: dict[str, Any] = register_commessa_and_write(
                    discord_user_id=req.discord_user_id,
                    display_name=req.display_name,
                    commessa_id=req.commessa_id,
                    jira_board_url=req.jira_board_url,
                    jira_project_key=req.jira_project_key,
                    pending_entry=req.pending_entry,
                    db_conn=conn,
                )
            finally:
                conn.close()
            return {
                "status": str(result.get("status", "ok")),
                "action": action,
                "result": result,
                "spreadsheet_url": f"https://docs.google.com/spreadsheets/d/{spreadsheet_id}",
            }
        except ValueError as exc:
            logger.warning("register_commessa_business_error", error=str(exc))
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            logger.exception("register_commessa_failed", error_type=type(exc).__name__, error=str(exc))
            raise HTTPException(status_code=500, detail="Errore interno durante registrazione commessa.") from exc

    if action == "download_tempo":
        req = parsed  # type: ignore[assignment]
        try:
            conn = _get_db_conn()
            try:
                _spreadsheet_id, jira_project_key = _load_pm_and_commessa(
                    discord_user_id=req.discord_user_id,
                    commessa_id=req.commessa_id,
                    db_conn=conn,
                )
                if not jira_project_key:
                    raise ValueError(f"Nessuna board Jira per {req.commessa_id} — usa /set-jira-board")
                result: dict[str, Any] = await download_tempo_hours(
                    discord_user_id=req.discord_user_id,
                    commessa_id=req.commessa_id,
                    jira_project_key=jira_project_key,
                    date_from=req.date_from,
                    date_to=req.date_to,
                    db_conn=conn,
                )
            finally:
                conn.close()
            logger.info(
                "download_tempo_completed",
                discord_user_id=req.discord_user_id,
                commessa_id=req.commessa_id,
                rows_written=result.get("rows_written"),
            )
            await _publish_agent_event(
                f"Import Tempo completato: {req.commessa_id}, scritte {result.get('rows_written', 0)} righe"
            )
            return {"status": "ok", "action": action, "result": result}
        except ValueError as exc:
            logger.warning("download_tempo_business_error", error=str(exc))
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            logger.exception(
                "download_tempo_failed",
                error_type=type(exc).__name__,
                error=str(exc),
            )
            raise HTTPException(status_code=500, detail="Errore interno durante download Tempo.") from exc

    if action == "set_jira_board":
        req = parsed  # type: ignore[assignment]
        jira_project_key: str | None = extract_jira_project_key(req.jira_url.strip())
        if not jira_project_key:
            raise HTTPException(
                status_code=400,
                detail="❌ URL non valido. Formato atteso: .../jira/software/projects/PROJ/boards/N",
            )
        try:
            conn = _get_db_conn()
            try:
                spreadsheet_id, _ = _load_pm_and_commessa(
                    discord_user_id=req.discord_user_id,
                    commessa_id=req.commessa_id,
                    db_conn=conn,
                )
                with conn.cursor() as cursor:
                    cursor.execute(
                        """
                        UPDATE commessa_registry
                        SET jira_board_url = %s, jira_project_key = %s, updated_at = NOW()
                        WHERE discord_user_id = %s AND LOWER(commessa_id) = LOWER(%s)
                        """,
                        (req.jira_url.strip(), jira_project_key, req.discord_user_id, req.commessa_id),
                    )
                conn.commit()
                _update_config_jira_fields(
                    spreadsheet_id=spreadsheet_id,
                    commessa_id=req.commessa_id,
                    jira_url=req.jira_url.strip(),
                    jira_project_key=jira_project_key,
                )
            finally:
                conn.close()
            return {
                "status": "ok",
                "action": action,
                "message": f"✅ Board Jira associata — project key: {jira_project_key}",
                "jira_project_key": jira_project_key,
            }
        except ValueError as exc:
            logger.warning("set_jira_board_business_error", error=str(exc))
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            logger.exception("set_jira_board_failed", error_type=type(exc).__name__, error=str(exc))
            raise HTTPException(status_code=500, detail="Errore interno durante associazione board Jira.") from exc

    if action == "ask":
        req = parsed  # type: ignore[assignment]
        try:
            conn = _get_db_conn()
            try:
                await _publish_agent_event("Nuova richiesta /ask ricevuta")
                spreadsheet_id: str = get_or_create_pm_file(req.discord_user_id, req.display_name, conn)
                session_payload: dict[str, Any] = await _load_ask_session(req.discord_user_id)
                messages: list[dict[str, str]] = list(session_payload.get("messages", []))
                pending_tool_call: dict[str, Any] | None = session_payload.get("pending_tool_call")
                awaiting_confirmation: bool = bool(session_payload.get("awaiting_confirmation", False))

                api_key: str = os.environ.get("OPENCLAW_API_KEY", "").strip()
                gateway_token: str = os.environ.get("OPENCLAW_GATEWAY_TOKEN", "").strip()
                token: str = gateway_token or api_key
                if not token:
                    raise ValueError("OPENCLAW_API_KEY mancante: necessario per action ask.")
                openclaw_base_url: str = os.environ.get("OPENCLAW_BASE_URL", "http://openclaw:18789").strip()
                openclaw_client = OpenClawClient(base_url=openclaw_base_url, api_key=token)
                ask_agent = AskAgent(
                    spreadsheet_id=spreadsheet_id,
                    db_conn=conn,
                    openclaw_client=openclaw_client,
                    discord_user_id=req.discord_user_id,
                    display_name=req.display_name,
                )

                question_text: str = req.question.strip()
                if awaiting_confirmation and pending_tool_call:
                    if question_text.lower() in {"si", "sì", "ok", "confermo", "procedi", "yes", "y"}:
                        tool_result: dict[str, Any] = ask_agent.execute_pending_tool(pending_tool_call)
                        await _clear_ask_session(req.discord_user_id)
                        await _publish_agent_event("Operazione in /ask confermata ed eseguita")
                        return {
                            "status": "answer",
                            "action": action,
                            "message": "✅ Operazione confermata ed eseguita con successo.",
                            "tool_result": tool_result,
                        }
                    await _clear_ask_session(req.discord_user_id)
                    await _publish_agent_event("Operazione in /ask annullata")
                    return {
                        "status": "answer",
                        "action": action,
                        "message": "Operazione annullata. Nessuna modifica applicata.",
                    }

                if not messages:
                    messages = [{"role": "system", "content": ask_agent._system_prompt()}]
                messages.append({"role": "user", "content": question_text})

                ask_result: dict[str, Any] = await ask_agent.ask(question_text, messages)

                if ask_result.get("status") == "awaiting_confirmation":
                    session_payload = {
                        "messages": messages,
                        "awaiting_confirmation": True,
                        "pending_tool_call": ask_result.get("pending_state"),
                    }
                    await _save_ask_session(req.discord_user_id, session_payload)
                    await _publish_agent_event("Richiesta /ask in attesa conferma utente")
                    return {
                        "status": "awaiting_confirmation",
                        "action": action,
                        "message": str(ask_result.get("message", "")),
                    }

                answer_text: str = str(ask_result.get("message", ""))
                messages.append({"role": "assistant", "content": answer_text})
                await _save_ask_session(
                    req.discord_user_id,
                    {
                        "messages": messages,
                        "awaiting_confirmation": False,
                        "pending_tool_call": None,
                    },
                )
                await _publish_agent_event("Richiesta /ask elaborata")
                return {"status": "answer", "action": action, "message": answer_text}
            finally:
                conn.close()
        except ValueError as exc:
            logger.warning("ask_business_error", error=str(exc))
            await _publish_agent_event(f"Errore /ask: {str(exc)}")
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            logger.exception("ask_failed", error_type=type(exc).__name__, error=str(exc))
            await _publish_agent_event("Errore interno durante /ask")
            raise HTTPException(status_code=500, detail="Errore interno durante ask.") from exc

    raise HTTPException(status_code=400, detail=f"Azione non supportata: {action}")


if __name__ == "__main__":
    uvicorn.run("main:app", host="0.0.0.0", port=8001, reload=False)

