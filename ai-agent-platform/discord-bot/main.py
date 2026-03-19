from __future__ import annotations

import json
import os
from typing import Any

import discord
import httpx
import structlog
from discord import app_commands
from discord.ext import commands

from modals import TrackHoursModal

logger = structlog.get_logger("discord_bot.main")

intents = discord.Intents.default()
intents.message_content = True
bot = commands.Bot(command_prefix="!", intents=intents)
tree = bot.tree

_ASK_SESSION_TTL_SECONDS: int = 300
_ask_session_fallback_store: dict[str, dict[str, Any]] = {}

try:
    import redis.asyncio as redis  # type: ignore
except Exception:  # pragma: no cover
    redis = None  # type: ignore


def _require_env(name: str) -> str:
    value: str = os.environ.get(name, "").strip()
    if not value:
        raise ValueError(f"Variabile ambiente mancante: {name}")
    return value


async def _get_session_state(discord_user_id: str) -> dict[str, Any]:
    if redis is None:
        return _ask_session_fallback_store.get(discord_user_id, {})
    redis_url: str = os.environ.get("REDIS_URL", "redis://redis:6379/0").strip()
    client = redis.from_url(redis_url, decode_responses=True)
    try:
        key: str = f"ask_session:{discord_user_id}"
        raw: str | None = await client.get(key)
        return json.loads(raw) if raw else {}
    finally:
        await client.close()


async def _set_session_state(discord_user_id: str, state: dict[str, Any]) -> None:
    if redis is None:
        _ask_session_fallback_store[discord_user_id] = state
        return
    redis_url: str = os.environ.get("REDIS_URL", "redis://redis:6379/0").strip()
    client = redis.from_url(redis_url, decode_responses=True)
    try:
        key: str = f"ask_session:{discord_user_id}"
        await client.setex(key, _ASK_SESSION_TTL_SECONDS, json.dumps(state, ensure_ascii=False))
    finally:
        await client.close()


async def _clear_session_state(discord_user_id: str) -> None:
    if redis is None:
        _ask_session_fallback_store.pop(discord_user_id, None)
        return
    redis_url: str = os.environ.get("REDIS_URL", "redis://redis:6379/0").strip()
    client = redis.from_url(redis_url, decode_responses=True)
    try:
        key: str = f"ask_session:{discord_user_id}"
        await client.delete(key)
    finally:
        await client.close()


async def _call_ask_backend(discord_user_id: str, display_name: str, question: str) -> tuple[str, str, dict[str, Any] | None]:
    base_url: str = os.environ.get("AGENT_TIME_TRACKING_URL", "http://agent-time-tracking:8001").rstrip("/")
    run_url: str = f"{base_url}/run"
    payload: dict[str, Any] = {
        "action": "ask",
        "discord_user_id": discord_user_id,
        "display_name": display_name,
        "question": question,
        "session_id": discord_user_id,
    }
    async with httpx.AsyncClient(timeout=90.0) as client:
        response: httpx.Response = await client.post(run_url, json=payload)
    if response.status_code >= 400:
        try:
            error_msg: str = str((response.json() or {}).get("detail", response.text))
        except Exception:
            error_msg = response.text
        raise ValueError(error_msg)
    data: dict[str, Any] = response.json()
    status: str = str(data.get("status", ""))
    message: str = str(data.get("message", ""))
    pending_state: dict[str, Any] | None = data.get("pending_state") if isinstance(data, dict) else None
    return status, message, pending_state


def _extract_direct_question(message: discord.Message) -> str:
    content: str = (message.content or "").strip()
    if not content:
        return ""
    if message.guild is None:
        return content
    current_bot = bot.user
    if current_bot is None:
        return ""
    mention_plain: str = f"<@{current_bot.id}>"
    mention_nick: str = f"<@!{current_bot.id}>"
    if mention_plain not in content and mention_nick not in content and current_bot not in message.mentions:
        return ""
    cleaned: str = content.replace(mention_plain, "").replace(mention_nick, "").strip()
    return cleaned


@bot.event
async def on_ready() -> None:
    guild_id_raw: str = _require_env("DISCORD_GUILD_ID")
    guild = discord.Object(id=int(guild_id_raw))
    tree.copy_global_to(guild=guild)
    await tree.sync(guild=guild)
    logger.info("discord_bot_ready", user=str(bot.user), guild_id=guild_id_raw)
    print(f"Bot online: {bot.user} — comandi sincronizzati")


@tree.command(name="track-hours", description="Traccia le ore lavorate su un progetto")
async def track_hours_cmd(interaction: discord.Interaction[Any]) -> None:
    await interaction.response.send_modal(TrackHoursModal())


@tree.command(
    name="download-from-jira",
    description="Scarica ore da Jira Tempo su Google Sheets",
)
@app_commands.describe(
    commessa="Codice commessa (es: COMM-042)",
    date_from="Data inizio YYYY-MM-DD",
    date_to="Data fine YYYY-MM-DD",
)
async def download_jira_cmd(
    interaction: discord.Interaction[Any],
    commessa: str,
    date_from: str,
    date_to: str,
) -> None:
    await interaction.response.defer(ephemeral=True)
    try:
        base_url: str = os.environ.get("AGENT_TIME_TRACKING_URL", "http://agent-time-tracking:8001").rstrip("/")
        run_url: str = f"{base_url}/run"
        payload: dict[str, Any] = {
            "action": "download_tempo",
            "discord_user_id": str(interaction.user.id),
            "commessa_id": commessa.strip(),
            "date_from": date_from.strip(),
            "date_to": date_to.strip(),
        }

        logger.info(
            "download_jira_started",
            run_url=run_url,
            commessa=commessa,
            date_from=date_from,
            date_to=date_to,
        )
        async with httpx.AsyncClient(timeout=120.0) as client:
            response: httpx.Response = await client.post(run_url, json=payload)

        if response.status_code >= 400:
            error_msg: str
            try:
                body: dict[str, Any] = response.json()
                error_msg = str(body.get("detail") or body)
            except Exception:
                error_msg = response.text
            logger.warning("download_jira_failed", status_code=response.status_code, error=error_msg)
            await interaction.followup.send(f"❌ Import fallito: {error_msg}", ephemeral=True)
            return

        data: dict[str, Any] = response.json()
        result: dict[str, Any] = data.get("result", {}) if isinstance(data, dict) else {}
        rows_written: int = int(result.get("rows_written", 0) or 0)
        duplicates_skipped: int = int(result.get("duplicates_skipped", 0) or 0)
        errors: list[Any] = result.get("errors", []) if isinstance(result, dict) else []

        response_lines: list[str] = [
            "✅ Import completato",
            f"Righe scritte: {rows_written} · Duplicati saltati: {duplicates_skipped}",
        ]
        if errors:
            compact_errors: str = "; ".join(str(item) for item in errors[:5])
            response_lines.append(f"⚠️ Errori: {compact_errors}")

        logger.info(
            "download_jira_completed",
            commessa=commessa,
            rows_written=rows_written,
            duplicates_skipped=duplicates_skipped,
            errors_count=len(errors),
        )
        await interaction.followup.send("\n".join(response_lines), ephemeral=True)
    except Exception as exc:
        logger.exception("download_jira_exception", error_type=type(exc).__name__, error=str(exc))
        await interaction.followup.send(f"❌ Errore durante import da Jira Tempo: {exc}", ephemeral=True)


@tree.command(
    name="set-jira-board",
    description="Associa o aggiorna la board Jira per una commessa",
)
@app_commands.describe(
    commessa="ID commessa (es: COMM-042)",
    jira_url="URL board Jira",
)
async def set_jira_board_cmd(
    interaction: discord.Interaction[Any],
    commessa: str,
    jira_url: str,
) -> None:
    await interaction.response.defer(ephemeral=True)
    try:
        base_url: str = os.environ.get("AGENT_TIME_TRACKING_URL", "http://agent-time-tracking:8001").rstrip("/")
        run_url: str = f"{base_url}/run"
        payload: dict[str, Any] = {
            "action": "set_jira_board",
            "discord_user_id": str(interaction.user.id),
            "display_name": interaction.user.display_name,
            "commessa_id": commessa.strip(),
            "jira_url": jira_url.strip(),
        }
        async with httpx.AsyncClient(timeout=30.0) as client:
            response: httpx.Response = await client.post(run_url, json=payload)
        if response.status_code >= 400:
            try:
                error_msg: str = str((response.json() or {}).get("detail", response.text))
            except Exception:
                error_msg = response.text
            await interaction.followup.send(f"❌ Errore set-jira-board: {error_msg}", ephemeral=True)
            return
        data: dict[str, Any] = response.json()
        await interaction.followup.send(str(data.get("message", "✅ Board Jira aggiornata")), ephemeral=True)
    except Exception as exc:
        logger.exception("set_jira_board_exception", error_type=type(exc).__name__, error=str(exc))
        await interaction.followup.send(f"❌ Errore durante set-jira-board: {exc}", ephemeral=True)


@tree.command(
    name="ask",
    description="Chiedi statistiche e info sulle tue commesse",
)
@app_commands.describe(domanda="La tua domanda in italiano")
async def ask_cmd(interaction: discord.Interaction[Any], domanda: str) -> None:
    await interaction.response.defer(ephemeral=True)
    discord_user_id: str = str(interaction.user.id)
    try:
        status, message, pending_state = await _call_ask_backend(
            discord_user_id=discord_user_id,
            display_name=interaction.user.display_name,
            question=domanda,
        )

        if status == "awaiting_confirmation":
            await _set_session_state(
                discord_user_id,
                {
                    "awaiting_confirmation": True,
                    "pending_state": pending_state,
                },
            )
            await interaction.followup.send(message, ephemeral=True)
            return

        await _set_session_state(
            discord_user_id,
            {
                "awaiting_confirmation": False,
                "pending_state": None,
                "awaiting_followup": True,
            },
        )
        await interaction.followup.send(message, ephemeral=True)
    except ValueError as exc:
        await interaction.followup.send(f"❌ Errore ask: {exc}", ephemeral=True)
    except Exception as exc:
        logger.exception("ask_cmd_exception", error_type=type(exc).__name__, error=str(exc))
        await interaction.followup.send(f"❌ Errore durante ask: {exc}", ephemeral=True)


@bot.event
async def on_message(message: discord.Message) -> None:
    if message.author.bot:
        return
    content: str = (message.content or "").strip()
    if not content or content.startswith("/"):
        await bot.process_commands(message)
        return

    discord_user_id: str = str(message.author.id)
    session: dict[str, Any] = await _get_session_state(discord_user_id)
    awaiting_confirmation: bool = bool(session.get("awaiting_confirmation", False))
    awaiting_followup: bool = bool(session.get("awaiting_followup", False))
    direct_question: str = _extract_direct_question(message)
    if not awaiting_confirmation and not awaiting_followup and not direct_question:
        await bot.process_commands(message)
        return

    # Privacy best-effort: se il follow-up arriva in canale, proviamo a rimuovere
    # il messaggio utente e continuiamo la conversazione in DM.
    if message.guild is not None:
        try:
            await message.delete()
        except Exception:
            logger.warning("followup_message_delete_failed", user_id=discord_user_id, channel_id=str(message.channel.id))

    try:
        question_text: str = content if (awaiting_confirmation or awaiting_followup) else direct_question
        if not question_text:
            await bot.process_commands(message)
            return
        status, reply_message, pending_state = await _call_ask_backend(
            discord_user_id=discord_user_id,
            display_name=message.author.display_name,
            question=question_text,
        )
        if status == "awaiting_confirmation":
            await _set_session_state(
                discord_user_id,
                {
                    "awaiting_confirmation": True,
                    "pending_state": pending_state,
                },
            )
        else:
            await _set_session_state(
                discord_user_id,
                {
                    "awaiting_confirmation": False,
                    "pending_state": None,
                    "awaiting_followup": True,
                },
            )
        dm_channel = await message.author.create_dm()
        await dm_channel.send(reply_message)
    except ValueError as exc:
        dm_channel = await message.author.create_dm()
        await dm_channel.send(f"❌ Errore ask: {exc}")
    except Exception as exc:
        logger.exception("on_message_ask_followup_exception", error_type=type(exc).__name__, error=str(exc))
        dm_channel = await message.author.create_dm()
        await dm_channel.send(f"❌ Errore durante ask: {exc}")

    await bot.process_commands(message)


def main() -> None:
    token: str = _require_env("DISCORD_BOT_TOKEN")
    bot.run(token)


if __name__ == "__main__":
    main()

