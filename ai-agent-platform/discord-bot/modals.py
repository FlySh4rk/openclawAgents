from __future__ import annotations

import os
import re
from typing import Any

import discord
import httpx
import structlog

logger = structlog.get_logger("discord_bot.modals")


class RegisterCommessaView(discord.ui.View):
    def __init__(self, pending_entry: dict[str, Any]) -> None:
        super().__init__(timeout=300)
        self.pending_entry = pending_entry

    @discord.ui.button(label="Apri registrazione commessa", style=discord.ButtonStyle.primary)
    async def open_new_commessa_modal(  # type: ignore[override]
        self,
        interaction: discord.Interaction[Any],
        _: discord.ui.Button["RegisterCommessaView"],
    ) -> None:
        await interaction.response.send_modal(NewCommessaModal(pending_entry=self.pending_entry))


class NewCommessaModal(discord.ui.Modal, title="Nuova commessa"):
    def __init__(self, pending_entry: dict[str, Any]) -> None:
        super().__init__()
        self.pending_entry = pending_entry
        commessa_default: str = str(pending_entry.get("commessa_id", "")).strip()
        self.commessa_confirm = discord.ui.TextInput(
            label="Conferma ID Commessa",
            default=commessa_default,
            required=True,
            max_length=50,
        )
        self.jira_url = discord.ui.TextInput(
            label="URL board Jira (opzionale)",
            placeholder="https://company.atlassian.net/.../boards/42",
            required=False,
            max_length=500,
        )
        self.add_item(self.commessa_confirm)
        self.add_item(self.jira_url)

    @staticmethod
    def _extract_project_key_from_url(url: str) -> str | None:
        match = re.search(r"/projects/([A-Z][A-Z0-9]+)/", url)
        return match.group(1) if match else None

    async def on_submit(self, interaction: discord.Interaction[Any]) -> None:
        await interaction.response.defer(ephemeral=True)
        try:
            commessa_id: str = str(self.commessa_confirm).strip()
            jira_url_value: str = str(self.jira_url).strip()
            jira_project_key: str = ""
            if jira_url_value:
                jira_project_key_match = self._extract_project_key_from_url(jira_url_value)
                if not jira_project_key_match:
                    await interaction.followup.send(
                        "❌ URL non valido. Formato atteso: .../jira/software/projects/PROJ/boards/N",
                        ephemeral=True,
                    )
                    return
                jira_project_key = jira_project_key_match

            payload: dict[str, Any] = {
                "action": "register_commessa",
                "discord_user_id": str(interaction.user.id),
                "display_name": interaction.user.display_name,
                "commessa_id": commessa_id,
                "jira_board_url": jira_url_value,
                "jira_project_key": jira_project_key,
                "pending_entry": self.pending_entry,
            }
            base_url: str = os.environ.get("AGENT_TIME_TRACKING_URL", "http://agent-time-tracking:8001").rstrip("/")
            run_url: str = f"{base_url}/run"
            async with httpx.AsyncClient(timeout=60.0) as client:
                response: httpx.Response = await client.post(run_url, json=payload)

            if response.status_code >= 400:
                error_msg: str
                try:
                    body: dict[str, Any] = response.json()
                    error_msg = str(body.get("detail") or body)
                except Exception:
                    error_msg = response.text
                await interaction.followup.send(f"❌ Errore registrazione commessa: {error_msg}", ephemeral=True)
                return

            data: dict[str, Any] = response.json()
            result: dict[str, Any] = data.get("result", {}) if isinstance(data, dict) else {}
            spreadsheet_url: str = (
                str(result.get("spreadsheet_url", "")).strip()
                or str(data.get("spreadsheet_url", "")).strip()
            )
            message: str = (
                "✅ Commessa registrata e ore salvate!\n"
                f"📁 **{commessa_id}**\n"
                f"🔗 [Apri il tuo file]({spreadsheet_url})"
            )
            await interaction.followup.send(message, ephemeral=True)
        except Exception as exc:
            logger.exception("new_commessa_submit_exception", error_type=type(exc).__name__, error=str(exc))
            await interaction.followup.send(f"❌ Errore durante la registrazione: {exc}", ephemeral=True)

    async def on_error(self, interaction: discord.Interaction[Any], error: Exception) -> None:
        logger.exception("new_commessa_modal_error", error_type=type(error).__name__, error=str(error))
        if interaction.response.is_done():
            await interaction.followup.send(f"❌ Errore: {error}", ephemeral=True)
            return
        await interaction.response.send_message(f"❌ Errore: {error}", ephemeral=True)


class TrackHoursModal(discord.ui.Modal, title="⏱  Traccia Ore Lavorate"):
    date_field = discord.ui.TextInput(
        label="Data",
        placeholder="2026-03-17",
        required=True,
        max_length=10,
        min_length=10,
    )

    hours_field = discord.ui.TextInput(
        label="Ore  (es: 7.5)",
        placeholder="7.5",
        required=True,
        max_length=5,
    )

    commessa_field = discord.ui.TextInput(
        label="ID Commessa",
        placeholder="COMM-042",
        required=True,
        max_length=50,
    )

    description_field = discord.ui.TextInput(
        label="Descrizione Attività (opzionale)",
        style=discord.TextStyle.paragraph,
        required=False,
        max_length=500,
    )

    note_field = discord.ui.TextInput(
        label="Nota (opzionale)",
        required=False,
        max_length=200,
    )

    async def on_submit(self, interaction: discord.Interaction[Any]) -> None:
        await interaction.response.defer(ephemeral=True)
        try:
            date_value: str = str(self.date_field).strip()
            commessa_id: str = str(self.commessa_field).strip()
            hours_value: float = float(str(self.hours_field).strip().replace(",", "."))
            payload: dict[str, Any] = {
                "action": "track_hours",
                "discord_user_id": str(interaction.user.id),
                "display_name": interaction.user.display_name,
                "commessa_id": commessa_id,
                "date": date_value,
                "hours": hours_value,
                "description": str(self.description_field).strip(),
                "note": str(self.note_field).strip(),
            }

            base_url: str = os.environ.get("AGENT_TIME_TRACKING_URL", "http://agent-time-tracking:8001").rstrip("/")
            run_url: str = f"{base_url}/run"
            logger.info("track_hours_submit_started", run_url=run_url, commessa_id=commessa_id)

            async with httpx.AsyncClient(timeout=30.0) as client:
                response: httpx.Response = await client.post(run_url, json=payload)

            if response.status_code >= 400:
                error_msg: str
                try:
                    body: dict[str, Any] = response.json()
                    error_msg = str(body.get("detail") or body)
                except Exception:
                    error_msg = response.text
                logger.warning(
                    "track_hours_submit_failed",
                    status_code=response.status_code,
                    error=error_msg,
                )
                await interaction.followup.send(
                    f"❌ Errore durante il tracciamento ore:\n{error_msg}",
                    ephemeral=True,
                )
                return

            data: dict[str, Any] = response.json()
            status: str = str(data.get("status", ""))

            if status == "unknown_commessa":
                pending_entry: dict[str, Any] = {
                    "discord_user_id": str(interaction.user.id),
                    "display_name": interaction.user.display_name,
                    "date": date_value,
                    "hours": hours_value,
                    "description": str(self.description_field).strip(),
                    "note": str(self.note_field).strip(),
                    "commessa_id": commessa_id,
                }
                await interaction.followup.send(
                    "ℹ️ Commessa non registrata. Premi il bottone qui sotto per completare la registrazione.",
                    view=RegisterCommessaView(pending_entry=pending_entry),
                    ephemeral=True,
                )
                return

            result: dict[str, Any] = data.get("result", {}) if isinstance(data, dict) else {}
            spreadsheet_url: str = str(result.get("spreadsheet_url", "")).strip()

            success_message: str = (
                "✅ Ore tracciate\n"
                f"📅 **{date_value}** · ⏱ **{hours_value}h** · 📁 **{commessa_id}**\n"
                f"👤 **{interaction.user.display_name}**\n"
                f"🔗 [Apri il tuo file]({spreadsheet_url})"
            )
            logger.info("track_hours_submit_completed", commessa_id=commessa_id)
            await interaction.followup.send(success_message, ephemeral=True)
        except Exception as exc:
            logger.exception("track_hours_submit_exception", error_type=type(exc).__name__, error=str(exc))
            await interaction.followup.send(
                f"❌ Errore durante il submit del form: {exc}",
                ephemeral=True,
            )

    async def on_error(self, interaction: discord.Interaction[Any], error: Exception) -> None:
        logger.exception("track_hours_modal_error", error_type=type(error).__name__, error=str(error))
        if interaction.response.is_done():
            await interaction.followup.send(
                f"❌ Si è verificato un errore: {error}",
                ephemeral=True,
            )
            return
        await interaction.response.send_message(
            f"❌ Si è verificato un errore: {error}",
            ephemeral=True,
        )

