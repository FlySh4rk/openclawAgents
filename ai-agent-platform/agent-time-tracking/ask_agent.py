from __future__ import annotations

import datetime as dt
import json
import os
import re
from dataclasses import dataclass
from typing import Any

import httpx
import structlog

from openai_config import MODEL_PRIMARY, chat
from services.gsheets_service import (
    register_commessa,
    read_budget_history,
    read_ore_commessa,
    read_tariffe,
    write_budget_for_month,
    write_time_entry,
    write_budget,
    write_tariffa,
)
from services.validation import validate_track_hours

logger = structlog.get_logger("ask_agent")


@dataclass
class OpenClawClient:
    base_url: str
    api_key: str
    timeout_seconds: float = 45.0

    async def run_responses(
        self,
        *,
        session_key: str,
        messages: list[dict[str, str]],
        tools: list[dict[str, Any]],
        system_prompt: str,
    ) -> dict[str, Any]:
        input_items: list[dict[str, Any]] = []
        for item in messages:
            role: str = str(item.get("role", "user"))
            content: str = str(item.get("content", ""))
            input_items.append(
                {
                    "type": "message",
                    "role": role,
                    "content": [{"type": "input_text", "text": content}],
                }
            )

        payload: dict[str, Any] = {
            "model": "openclaw",
            "input": input_items,
            "tools": tools,
            "instructions": system_prompt,
            "stream": False,
            "user": session_key,
        }
        headers: dict[str, str] = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

        async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
            response: httpx.Response = await client.post(
                f"{self.base_url.rstrip('/')}/v1/responses",
                headers=headers,
                json=payload,
            )
        if response.status_code >= 400:
            raise ValueError(f"OpenClaw HTTP error {response.status_code}: {response.text[:500]}")
        return response.json()


class AskAgent:
    def __init__(
        self,
        spreadsheet_id: str,
        db_conn: Any,
        openclaw_client: OpenClawClient,
        *,
        discord_user_id: str,
        display_name: str,
    ) -> None:
        self.spreadsheet_id = spreadsheet_id
        self.db_conn = db_conn
        self.openclaw_client = openclaw_client
        self.discord_user_id = discord_user_id
        self.display_name = display_name
        self.max_iterations = 10

    def _system_prompt(self) -> str:
        return (
            f"Sei un assistente di project management per il PM {self.display_name}. "
            "Hai accesso ai dati di time tracking, budget e tariffe delle sue commesse su Google Sheets. "
            "Quando richiesto, fornisci anche analisi budget mese per mese. "
            "Nel linguaggio utente, i termini 'progetto' e 'commessa' possono essere sinonimi: "
            "se l'utente dice 'progetto X', interpreta X come possibile commessa_id. "
            "Rispondi sempre in italiano, in modo sintetico e leggibile su Discord "
            "(usa bold **testo**, emoji, elenchi puntati con •). "
            "Per i calcoli monetari usa sempre il simbolo €. "
            "Quando l'utente chiede di tracciare/inserire/aggiungere ore, usa sempre il tool "
            "`track_hours_commessa` e non dichiarare mai un inserimento se il tool non e' stato eseguito con successo. "
            "Quando l'utente chiede di creare/aggiungere una nuova commessa o progetto, usa il tool "
            "`create_commessa` con il codice indicato."
            "Gestisci il file PM in linguaggio naturale per le operazioni supportate (ore, commesse, budget, tariffe), "
            "chiedendo conferma solo dove previsto."
            "Se la domanda NON e' pertinente a gestione progetti/commesse, budget, tariffe o tracking ore, "
            "rispondi con un messaggio di cortesia breve e simpatico (usa 1-2 emoji) dicendo che sei "
            "programmato per supportare solo project management e time tracking; per tutto il resto invita "
            "a chiedere a Salvatore."
            "Se la domanda riguarda una commessa specifica e non viene indicata, chiedi quale commessa. "
            "Per domande di modifica (imposta budget, aggiorna tariffa) chiedi sempre conferma prima di scrivere."
        )

    @staticmethod
    def _normalize_question_aliases(question: str) -> str:
        # Supporta frasi come "progetto COMM-123" interpretandole come "commessa COMM-123".
        return re.sub(
            r"\bprogetto\s+([A-Za-z0-9][A-Za-z0-9\-_]{1,})\b",
            r"commessa \1",
            question,
            flags=re.IGNORECASE,
        )

    @staticmethod
    def _env_flag(name: str, default: bool) -> bool:
        raw: str = os.environ.get(name, "").strip().lower()
        if not raw:
            return default
        return raw in {"1", "true", "yes", "y", "on"}

    @staticmethod
    def _env_csv_keywords(name: str) -> list[str]:
        raw: str = os.environ.get(name, "").strip()
        if not raw:
            return []
        return [item.strip().lower() for item in raw.split(",") if item.strip()]

    @staticmethod
    def _is_clearly_offtopic(question: str) -> bool:
        if not AskAgent._env_flag("ASK_OFFTOPIC_FILTER_ENABLED", True):
            return False

        text: str = question.strip().lower()
        if not text:
            return False

        domain_keywords: list[str] = [
            "commessa",
            "progetto",
            "budget",
            "tariff",
            "ore",
            "ora",
            "minut",
            "jira",
            "tempo",
            "timesheet",
            "track",
            "traccia",
            "aggiung",
            "registra",
            "inserisc",
            "censis",
            "download",
            "gdrive",
            "sheet",
            "foglio",
            "costo",
            "burn rate",
            "residuo",
            "board",
        ]
        domain_keywords.extend(AskAgent._env_csv_keywords("ASK_DOMAIN_EXTRA_KEYWORDS"))
        if any(keyword in text for keyword in domain_keywords):
            return False

        # Euristica conservativa: blocca richieste chiaramente fuori contesto.
        offtopic_keywords: list[str] = [
            "meteo",
            "temperatura",
            "barzelletta",
            "meme",
            "ricetta",
            "ristorante",
            "film",
            "serie tv",
            "musica",
            "canzone",
            "calcio",
            "partita",
            "borsa",
            "crypto",
            "bitcoin",
            "notizie",
            "politica",
            "traduci",
            "email",
            "oroscopo",
            "vacanza",
        ]
        offtopic_keywords.extend(AskAgent._env_csv_keywords("ASK_OFFTOPIC_EXTRA_KEYWORDS"))
        if any(keyword in text for keyword in offtopic_keywords):
            return True

        generic_patterns: tuple[str, ...] = (
            r"^\s*chi\s+e[’']?\s+",
            r"^\s*cosa\s+ne\s+pensi",
            r"^\s*quanto\s+fa\s+[0-9]",
            r"^\s*raccontami\s+",
        )
        return any(re.search(pattern, text, flags=re.IGNORECASE) for pattern in generic_patterns)

    def _tools_schema(self) -> list[dict[str, Any]]:
        return [
            {
                "type": "function",
                "function": {
                    "name": "create_commessa",
                    "description": "Crea una nuova commessa/progetto nel file PM (nuovo foglio + config).",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "commessa_id": {"type": "string"},
                            "jira_board_url": {"type": "string"},
                            "jira_project_key": {"type": "string"},
                        },
                        "required": ["commessa_id"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "track_hours_commessa",
                    "description": "Registra ore su una commessa (scrittura diretta time tracking).",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "commessa_id": {"type": "string"},
                            "date": {"type": "string"},
                            "hours": {"type": "number"},
                            "description": {"type": "string"},
                            "note": {"type": "string"},
                        },
                        "required": ["commessa_id", "date", "hours"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "get_ore_commessa",
                    "description": "Legge ore commessa, aggrega per utente/periodo e stima costi con tariffe.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "commessa_id": {"type": "string"},
                            "date_from": {"type": "string"},
                            "date_to": {"type": "string"},
                            "utente": {"type": "string"},
                        },
                        "required": ["commessa_id"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "get_budget_commessa",
                    "description": "Legge budget commessa, consumato/residuo/burn-rate e stato rischio.",
                    "parameters": {
                        "type": "object",
                        "properties": {"commessa_id": {"type": "string"}},
                        "required": ["commessa_id"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "get_budget_mensile_commessa",
                    "description": "Legge storico budget mensile della commessa (da _config/_budget_history).",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "commessa_id": {"type": "string"},
                            "anno": {"type": "integer"},
                        },
                        "required": ["commessa_id"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "get_tariffe",
                    "description": "Legge tariffe orarie utenti.",
                    "parameters": {
                        "type": "object",
                        "properties": {"utenti": {"type": "array", "items": {"type": "string"}}},
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "get_tutte_commesse",
                    "description": "Overview tutte le commesse con stato budget.",
                    "parameters": {"type": "object", "properties": {}},
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "set_budget_commessa",
                    "description": "Imposta budget commessa (richiede conferma utente).",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "commessa_id": {"type": "string"},
                            "budget_eur": {"type": "number"},
                            "data_inizio": {"type": "string"},
                            "data_fine": {"type": "string"},
                        },
                        "required": ["commessa_id", "budget_eur"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "set_budget_commessa_mensile_annuale",
                    "description": "Imposta budget mensile per tutti i mesi di un anno.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "commessa_id": {"type": "string"},
                            "budget_mensile_eur": {"type": "number"},
                            "anno": {"type": "integer"},
                        },
                        "required": ["commessa_id", "budget_mensile_eur", "anno"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "set_tariffa_utente",
                    "description": "Imposta tariffa oraria utente (richiede conferma utente).",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "nome_utente": {"type": "string"},
                            "tariffa_oraria": {"type": "number"},
                            "ruolo": {"type": "string"},
                        },
                        "required": ["nome_utente", "tariffa_oraria"],
                    },
                },
            },
        ]

    @staticmethod
    def _is_confirmation(text: str) -> bool:
        normalized: str = text.strip().lower()
        return normalized in {"si", "sì", "ok", "confermo", "procedi", "yes", "y"}

    @staticmethod
    def _looks_like_track_request(question: str) -> bool:
        return bool(
            re.search(
                r"\b(traccia\w*|aggiung\w*|registra\w*|inserisc\w*|censis\w*)\b",
                question,
                flags=re.IGNORECASE,
            )
            and re.search(r"\b(ore?|h|minuti|min)\b", question, flags=re.IGNORECASE)
        )

    @staticmethod
    def _parse_natural_date(question: str) -> str | None:
        iso_match = re.search(r"\b(20\d{2}-\d{2}-\d{2})\b", question)
        if iso_match:
            return iso_match.group(1)

        slash_match = re.search(r"\b([0-3]?\d)/([01]?\d)/(20\d{2})\b", question)
        if slash_match:
            day = int(slash_match.group(1))
            month = int(slash_match.group(2))
            year = int(slash_match.group(3))
            try:
                return dt.date(year, month, day).isoformat()
            except ValueError:
                return None

        month_map: dict[str, int] = {
            "gennaio": 1,
            "febbraio": 2,
            "marzo": 3,
            "aprile": 4,
            "maggio": 5,
            "giugno": 6,
            "luglio": 7,
            "agosto": 8,
            "settembre": 9,
            "ottobre": 10,
            "novembre": 11,
            "dicembre": 12,
        }
        ext_match = re.search(
            r"\b(?:il\s+)?([0-3]?\d)\s+"
            r"(gennaio|febbraio|marzo|aprile|maggio|giugno|luglio|agosto|settembre|ottobre|novembre|dicembre)"
            r"\s+(20\d{2})\b",
            question,
            flags=re.IGNORECASE,
        )
        if ext_match:
            day = int(ext_match.group(1))
            month_name = ext_match.group(2).lower()
            year = int(ext_match.group(3))
            month = month_map.get(month_name)
            if month is None:
                return None
            try:
                return dt.date(year, month, day).isoformat()
            except ValueError:
                return None
        return None

    @staticmethod
    def _extract_description(question: str) -> str:
        explicit_match = re.search(
            r"(?:descrizione|attivit[àa])\s*(?:è|e'|:)?\s*(.+)$",
            question,
            flags=re.IGNORECASE,
        )
        if explicit_match:
            return explicit_match.group(1).strip().strip('"')
        activity_match = re.search(r"per\s+l[' ]attivit[àa]\s+(.+)$", question, flags=re.IGNORECASE)
        if activity_match:
            return activity_match.group(1).strip().strip('"')
        return ""

    @staticmethod
    def _parse_hours_value(question: str) -> float | None:
        normalized_question: str = question.replace("’", "'")

        # Casi colloquiali: "mezz'ora", "mezza ora", "un'ora", "un'ora e mezza",
        # "un quarto d'ora", "tre quarti d'ora"
        colloquial_patterns: list[tuple[str, float]] = [
            (r"\bmezz[' ]?ora\b", 0.5),
            (r"\bmezza\s+ora\b", 0.5),
            (r"\bun\s+quarto\s+d[' ]?ora\b", 0.25),
            (r"\bun\s+quarto\s+ora\b", 0.25),
            (r"\btre\s+quarti\s+d[' ]?ora\b", 0.75),
            (r"\btre\s+quarti\s+ora\b", 0.75),
            (r"\bun[' ]?ora\s+e\s+mezza\b", 1.5),
            (r"\buna\s+ora\s+e\s+mezza\b", 1.5),
            (r"\bun[' ]?ora\s+e\s+un\s+quarto\b", 1.25),
            (r"\buna\s+ora\s+e\s+un\s+quarto\b", 1.25),
            (r"\bun[' ]?ora\s+e\s+tre\s+quarti\b", 1.75),
            (r"\buna\s+ora\s+e\s+tre\s+quarti\b", 1.75),
            (r"\bun[' ]?ora\b", 1.0),
            (r"\buna\s+ora\b", 1.0),
        ]
        for pattern, value in colloquial_patterns:
            if re.search(pattern, normalized_question, flags=re.IGNORECASE):
                return value

        # Formati con ore/minuti: "1h30", "1 h 30", "1h", "90 minuti"
        hm_match = re.search(r"\b([0-9]{1,2})\s*h\s*([0-9]{1,2})\b", normalized_question, flags=re.IGNORECASE)
        if hm_match:
            h_value: int = int(hm_match.group(1))
            m_value: int = int(hm_match.group(2))
            return round(h_value + (m_value / 60.0), 2)
        h_match = re.search(r"\b([0-9]+(?:[.,][0-9]+)?)\s*h\b", normalized_question, flags=re.IGNORECASE)
        if h_match:
            return float(h_match.group(1).replace(",", "."))
        min_match = re.search(r"\b([0-9]{1,3})\s*min(?:uti)?\b", normalized_question, flags=re.IGNORECASE)
        if min_match:
            minutes: int = int(min_match.group(1))
            return round(minutes / 60.0, 2)

        # Casi numerici: "2 ore", "2.5 ore", "2,5 ore", "1 ora"
        numeric_match = re.search(r"\b([0-9]+(?:[.,][0-9]+)?)\s*ore?\b", normalized_question, flags=re.IGNORECASE)
        if numeric_match:
            return float(numeric_match.group(1).replace(",", "."))

        # Casi in lettere: "due ore", "due ore e mezzo", "tre ore e un quarto"
        quarter_match = re.search(
            r"\b(uno|una|un|due|tre|quattro|cinque|sei|sette|otto|nove|dieci|undici|dodici|tredici|quattordici|quindici|sedici)\b"
            r"\s*ore?\s*e\s*un\s+quarto\b",
            normalized_question,
            flags=re.IGNORECASE,
        )
        if quarter_match:
            units_map: dict[str, int] = {
                "uno": 1,
                "una": 1,
                "un": 1,
                "due": 2,
                "tre": 3,
                "quattro": 4,
                "cinque": 5,
                "sei": 6,
                "sette": 7,
                "otto": 8,
                "nove": 9,
                "dieci": 10,
                "undici": 11,
                "dodici": 12,
                "tredici": 13,
                "quattordici": 14,
                "quindici": 15,
                "sedici": 16,
            }
            return float(units_map.get(quarter_match.group(1).lower(), 0)) + 0.25
        three_quarters_match = re.search(
            r"\b(uno|una|un|due|tre|quattro|cinque|sei|sette|otto|nove|dieci|undici|dodici|tredici|quattordici|quindici|sedici)\b"
            r"\s*ore?\s*e\s*tre\s+quarti\b",
            normalized_question,
            flags=re.IGNORECASE,
        )
        if three_quarters_match:
            units_map = {
                "uno": 1,
                "una": 1,
                "un": 1,
                "due": 2,
                "tre": 3,
                "quattro": 4,
                "cinque": 5,
                "sei": 6,
                "sette": 7,
                "otto": 8,
                "nove": 9,
                "dieci": 10,
                "undici": 11,
                "dodici": 12,
                "tredici": 13,
                "quattordici": 14,
                "quindici": 15,
                "sedici": 16,
            }
            return float(units_map.get(three_quarters_match.group(1).lower(), 0)) + 0.75

        units: dict[str, int] = {
            "zero": 0,
            "uno": 1,
            "una": 1,
            "un": 1,
            "due": 2,
            "tre": 3,
            "quattro": 4,
            "cinque": 5,
            "sei": 6,
            "sette": 7,
            "otto": 8,
            "nove": 9,
            "dieci": 10,
            "undici": 11,
            "dodici": 12,
            "tredici": 13,
            "quattordici": 14,
            "quindici": 15,
            "sedici": 16,
        }
        words_pattern: str = "|".join(sorted(units.keys(), key=len, reverse=True))
        words_match = re.search(
            rf"\b({words_pattern})\b\s*ore?\b(?:\s*(?:e|virgola)\s*(mezzo|cinque))?",
            normalized_question,
            flags=re.IGNORECASE,
        )
        if not words_match:
            words_match = re.search(
                rf"\b({words_pattern})\b\s*ora\b(?:\s*(?:e|virgola)\s*(mezzo|cinque))?",
                normalized_question,
                flags=re.IGNORECASE,
            )
        if not words_match:
            return None
        base_word: str = words_match.group(1).lower()
        fraction_word: str | None = words_match.group(2).lower() if words_match.group(2) else None
        base_value: float = float(units.get(base_word, -1))
        if base_value < 0:
            return None
        if fraction_word == "mezzo":
            return base_value + 0.5
        if fraction_word == "cinque":
            return base_value + 0.5
        return base_value

    def _parse_track_hours_intent(self, question: str) -> dict[str, Any] | None:
        if not self._looks_like_track_request(question):
            return None

        hours_value: float | None = self._parse_hours_value(question)
        commessa_match = re.search(
            r"\b(?:commessa|progetto)\s+([A-Za-z0-9][A-Za-z0-9\-_]{1,})\b",
            question,
            flags=re.IGNORECASE,
        )
        parsed_date: str | None = self._parse_natural_date(question)

        missing: list[str] = []
        if hours_value is None:
            missing.append("ore")
        if not commessa_match:
            missing.append("commessa/progetto")
        if not parsed_date:
            missing.append("data")
        if missing:
            return {"missing": missing}

        commessa_id: str = str(commessa_match.group(1)).strip()
        description: str = self._extract_description(question)
        return {
            "commessa_id": commessa_id,
            "date": parsed_date,
            "hours": hours_value,
            "description": description,
            "note": "",
        }

    @staticmethod
    def _looks_like_create_commessa_request(question: str) -> bool:
        lowered: str = question.lower()
        # Evita falsi positivi: richieste budget/ore/tariffe non sono creazione commessa.
        if any(token in lowered for token in ("budget", "ore", "ora", "tariff", "costo")):
            return False
        return bool(
            re.search(
                r"\b(crea\w*|aggiung\w*|censisci\w*|registra\w*)\b",
                question,
                flags=re.IGNORECASE,
            )
            and re.search(r"\b(commessa|progetto)\b", question, flags=re.IGNORECASE)
        )

    def _parse_create_commessa_intent(self, question: str) -> dict[str, Any] | None:
        if not self._looks_like_create_commessa_request(question):
            return None
        code_match = re.search(
            r"\b(?:codice|commessa|progetto)\s+([A-Za-z0-9][A-Za-z0-9\-_]{1,})\b",
            question,
            flags=re.IGNORECASE,
        )
        if not code_match:
            return {"missing": ["codice commessa/progetto"]}
        jira_url_match = re.search(r"\bhttps?://\S+\b", question, flags=re.IGNORECASE)
        jira_key_match = re.search(r"\bjira(?:\s*key)?\s*([A-Z][A-Z0-9]+)\b", question, flags=re.IGNORECASE)
        return {
            "commessa_id": str(code_match.group(1)).strip(),
            "jira_board_url": str(jira_url_match.group(0)).strip() if jira_url_match else "",
            "jira_project_key": str(jira_key_match.group(1)).strip() if jira_key_match else "",
        }

    def _tool_track_hours_commessa(
        self,
        commessa_id: str,
        date: str,
        hours: float,
        description: str = "",
        note: str = "",
    ) -> dict[str, Any]:
        canonical_commessa_id: str = self._resolve_commessa_id(commessa_id)
        validation_result: dict[str, Any] = validate_track_hours(
            date=date,
            hours=hours,
            commessa_id=canonical_commessa_id,
        )
        if not bool(validation_result.get("valid")):
            raise ValueError(str(validation_result.get("error") or "Validazione tracciamento non superata."))
        return write_time_entry(
            discord_user_id=self.discord_user_id,
            display_name=self.display_name,
            commessa_id=canonical_commessa_id,
            date=date,
            hours=hours,
            description=description,
            note=note,
            db_conn=self.db_conn,
        )

    def _tool_create_commessa(
        self,
        commessa_id: str,
        jira_board_url: str = "",
        jira_project_key: str = "",
    ) -> dict[str, Any]:
        requested: str = commessa_id.strip()
        with self.db_conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT commessa_id
                FROM commessa_registry
                WHERE discord_user_id = %s AND LOWER(commessa_id) = LOWER(%s)
                ORDER BY updated_at DESC
                LIMIT 1
                """,
                (self.discord_user_id, requested),
            )
            row: tuple[Any, ...] | None = cursor.fetchone()
        if row and row[0]:
            return {"status": "exists", "commessa_id": str(row[0]).strip()}

        result: dict[str, Any] = register_commessa(
            spreadsheet_id=self.spreadsheet_id,
            commessa_id=requested,
            jira_board_url=jira_board_url.strip(),
            jira_project_key=jira_project_key.strip(),
            db_conn=self.db_conn,
        )
        return {
            "status": "created",
            "commessa_id": requested,
            "sheet_gid_ore": str(result.get("sheet_gid_ore", "")),
            "spreadsheet_url": f"https://docs.google.com/spreadsheets/d/{self.spreadsheet_id}",
        }

    def _detect_pending_write_intent(self, question: str) -> dict[str, Any] | None:
        annual_budget_match = re.search(
            r"(?:aggiung\w*|impost\w*)\s+([0-9]+(?:[.,][0-9]+)?)(k)?\s*(?:€|euro)?\s+di\s+budget\s+"
            r"(?:al|alla|sul|sulla)\s+(?:progetto|commessa)\s+([A-Za-z0-9\-_]+)\s+"
            r"(?:per\s+ogni\s+mese\s+di\s+(?:quest[’' ]anno|(?:l[’' ]?)?anno\s+([0-9]{4})))",
            question,
            flags=re.IGNORECASE,
        )
        if annual_budget_match:
            raw_amount: float = float(annual_budget_match.group(1).replace(",", "."))
            amount: float = raw_amount * 1000.0 if annual_budget_match.group(2) else raw_amount
            commessa_id: str = annual_budget_match.group(3)
            year_group: str | None = annual_budget_match.group(4)
            anno: int = int(year_group) if year_group else dt.date.today().year
            return {
                "tool_name": "set_budget_commessa_mensile_annuale",
                "args": {
                    "commessa_id": commessa_id,
                    "budget_mensile_eur": amount,
                    "anno": anno,
                },
            }

        budget_add_match = re.search(
            r"(?:aggiung\w*|impost\w*)\s+([0-9]+(?:[.,][0-9]+)?)(k)?\s*(?:€|euro)?\s+di\s+budget\s+(?:al|alla|sul|sulla)\s+(?:progetto|commessa)\s+([A-Za-z0-9\-_]+)",
            question,
            flags=re.IGNORECASE,
        )
        if budget_add_match:
            raw_amount: float = float(budget_add_match.group(1).replace(",", "."))
            amount: float = raw_amount * 1000.0 if budget_add_match.group(2) else raw_amount
            commessa_id: str = budget_add_match.group(3)
            data_fine_match = re.search(r"fino al\s+([0-9]{4}-[0-9]{2}-[0-9]{2})", question)
            pending_args: dict[str, Any] = {
                "commessa_id": commessa_id,
                "budget_eur": amount,
                "data_inizio": dt.date.today().isoformat(),
                "data_fine": data_fine_match.group(1) if data_fine_match else "",
            }
            return {"tool_name": "set_budget_commessa", "args": pending_args}

        budget_match = re.search(
            r"imposta budget\s+([A-Za-z0-9\-_]+)\s+a\s+([0-9]+(?:[.,][0-9]+)?)",
            question,
            flags=re.IGNORECASE,
        )
        if budget_match:
            commessa_id: str = budget_match.group(1)
            budget_eur: float = float(budget_match.group(2).replace(",", "."))
            data_fine_match = re.search(r"fino al\s+([0-9]{4}-[0-9]{2}-[0-9]{2})", question)
            pending_args: dict[str, Any] = {
                "commessa_id": commessa_id,
                "budget_eur": budget_eur,
                "data_inizio": dt.date.today().isoformat(),
                "data_fine": data_fine_match.group(1) if data_fine_match else "",
            }
            return {"tool_name": "set_budget_commessa", "args": pending_args}

        tariffa_match = re.search(
            r"imposta tariffa\s+(.+?)\s+([0-9]+(?:[.,][0-9]+)?)\s*euro",
            question,
            flags=re.IGNORECASE,
        )
        if tariffa_match:
            nome_utente: str = tariffa_match.group(1).strip()
            tariffa_oraria: float = float(tariffa_match.group(2).replace(",", "."))
            ruolo_match = re.search(r"ora\s+(.+)$", question, flags=re.IGNORECASE)
            pending_args = {
                "nome_utente": nome_utente,
                "tariffa_oraria": tariffa_oraria,
                "ruolo": ruolo_match.group(1).strip() if ruolo_match else "",
            }
            return {"tool_name": "set_tariffa_utente", "args": pending_args}
        return None

    def _execute_tool(self, tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
        handlers: dict[str, Any] = {
            "create_commessa": self._tool_create_commessa,
            "track_hours_commessa": self._tool_track_hours_commessa,
            "get_ore_commessa": self._tool_get_ore_commessa,
            "get_budget_commessa": self._tool_get_budget_commessa,
            "get_budget_mensile_commessa": self._tool_get_budget_mensile_commessa,
            "get_tariffe": self._tool_get_tariffe,
            "get_tutte_commesse": self._tool_get_tutte_commesse,
            "set_budget_commessa": self._tool_set_budget_commessa,
            "set_budget_commessa_mensile_annuale": self._tool_set_budget_commessa_mensile_annuale,
            "set_tariffa_utente": self._tool_set_tariffa_utente,
        }
        if tool_name not in handlers:
            raise ValueError(f"Tool non supportato: {tool_name}")
        return handlers[tool_name](**args)

    def _resolve_commessa_id(self, commessa_id: str) -> str:
        requested: str = commessa_id.strip()
        with self.db_conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT commessa_id
                FROM commessa_registry
                WHERE discord_user_id = %s AND LOWER(commessa_id) = LOWER(%s)
                ORDER BY updated_at DESC
                LIMIT 1
                """,
                (self.discord_user_id, requested),
            )
            row: tuple[Any, ...] | None = cursor.fetchone()
        if not row or not row[0]:
            raise ValueError(f"Commessa {requested} non trovata.")
        return str(row[0]).strip()

    def execute_pending_tool(self, pending_tool_call: dict[str, Any]) -> dict[str, Any]:
        tool_name: str = str(pending_tool_call.get("tool_name", ""))
        args: dict[str, Any] = dict(pending_tool_call.get("args", {}))
        return self._execute_tool(tool_name, args)

    def _tool_get_ore_commessa(
        self,
        commessa_id: str,
        date_from: str | None = None,
        date_to: str | None = None,
        utente: str | None = None,
    ) -> dict[str, Any]:
        canonical_commessa_id: str = self._resolve_commessa_id(commessa_id)
        rows: list[dict[str, Any]] = read_ore_commessa(
            spreadsheet_id=self.spreadsheet_id,
            commessa_id=canonical_commessa_id,
            date_from=date_from,
            date_to=date_to,
            utente=utente,
        )
        total_hours: float = round(sum(float(row.get("ore", 0.0)) for row in rows), 2)
        by_user: dict[str, float] = {}
        for row in rows:
            name: str = str(row.get("utente", "")).strip()
            by_user[name] = round(by_user.get(name, 0.0) + float(row.get("ore", 0.0)), 2)

        tariffs: dict[str, dict[str, Any]] = read_tariffe(self.spreadsheet_id, utenti=list(by_user.keys()))
        total_cost: float = 0.0
        cost_by_user: dict[str, float] = {}
        for name, hours in by_user.items():
            tariffa: float = float((tariffs.get(name) or {}).get("tariffa", 0.0))
            cost: float = round(hours * tariffa, 2)
            cost_by_user[name] = cost
            total_cost += cost

        return {
            "commessa_id": canonical_commessa_id,
            "date_from": date_from,
            "date_to": date_to,
            "totale_ore": round(total_hours, 2),
            "ore_per_utente": by_user,
            "costo_totale_eur": round(total_cost, 2),
            "costo_per_utente_eur": cost_by_user,
            "righe": rows,
        }

    def _tool_get_tariffe(self, utenti: list[str] | None = None) -> dict[str, Any]:
        return {"tariffe": read_tariffe(self.spreadsheet_id, utenti=utenti)}

    def _tool_get_budget_commessa(self, commessa_id: str) -> dict[str, Any]:
        canonical_commessa_id: str = self._resolve_commessa_id(commessa_id)
        with self.db_conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT budget_eur, data_inizio, data_fine
                FROM commessa_registry
                WHERE discord_user_id = %s AND LOWER(commessa_id) = LOWER(%s)
                ORDER BY updated_at DESC
                LIMIT 1
                """,
                (self.discord_user_id, canonical_commessa_id),
            )
            row: tuple[Any, ...] | None = cursor.fetchone()
        if not row:
            raise ValueError(f"Commessa {canonical_commessa_id} non trovata.")

        budget_eur: float = float(row[0] or 0.0)
        data_inizio: dt.date | None = row[1]
        data_fine: dt.date | None = row[2]

        ore_info: dict[str, Any] = self._tool_get_ore_commessa(commessa_id=canonical_commessa_id)
        budget_consumato: float = float(ore_info.get("costo_totale_eur", 0.0))
        budget_residuo: float = round(budget_eur - budget_consumato, 2)
        percentuale: float = round((budget_consumato / budget_eur * 100.0), 2) if budget_eur > 0 else 0.0

        oggi: dt.date = dt.date.today()
        settimane_trascorse: float = 1.0
        if data_inizio and oggi > data_inizio:
            settimane_trascorse = max((oggi - data_inizio).days / 7.0, 1.0)
        burn_rate_settimanale: float = round(budget_consumato / settimane_trascorse, 2) if settimane_trascorse > 0 else 0.0

        data_esaurimento_prevista: str | None = None
        if burn_rate_settimanale > 0:
            settimane_restanti: float = budget_residuo / burn_rate_settimanale
            esaurimento: dt.date = oggi + dt.timedelta(days=max(int(settimane_restanti * 7), 0))
            data_esaurimento_prevista = esaurimento.isoformat()

        giorni_alla_scadenza: int | None = None
        if data_fine:
            giorni_alla_scadenza = (data_fine - oggi).days

        stato: str = "in_budget"
        if budget_residuo < 0:
            stato = "sforato"
        elif data_fine and data_esaurimento_prevista and dt.date.fromisoformat(data_esaurimento_prevista) < data_fine:
            stato = "a_rischio"

        return {
            "commessa_id": canonical_commessa_id,
            "budget_totale_eur": budget_eur,
            "budget_consumato_eur": round(budget_consumato, 2),
            "budget_residuo_eur": budget_residuo,
            "percentuale_consumata": percentuale,
            "burn_rate_settimanale_eur": burn_rate_settimanale,
            "data_esaurimento_prevista": data_esaurimento_prevista,
            "giorni_alla_scadenza": giorni_alla_scadenza,
            "stato": stato,
        }

    def _tool_get_budget_mensile_commessa(self, commessa_id: str, anno: int | None = None) -> dict[str, Any]:
        canonical_commessa_id: str = self._resolve_commessa_id(commessa_id)
        records: list[dict[str, Any]] = read_budget_history(
            spreadsheet_id=self.spreadsheet_id,
            commessa_id=canonical_commessa_id,
            anno=anno,
        )
        totale_mensili: float = round(sum(float(item.get("budget_mensile_eur", 0.0)) for item in records), 2)
        return {
            "commessa_id": canonical_commessa_id,
            "anno": anno,
            "mesi": records,
            "totale_budget_mensile_eur": totale_mensili,
            "numero_mesi": len(records),
        }

    def _tool_get_tutte_commesse(self) -> dict[str, Any]:
        with self.db_conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT commessa_id
                FROM commessa_registry
                WHERE discord_user_id = %s
                ORDER BY commessa_id
                """,
                (self.discord_user_id,),
            )
            rows: list[tuple[Any, ...]] = cursor.fetchall() or []
        items: list[dict[str, Any]] = []
        for row in rows:
            commessa_id: str = str(row[0])
            try:
                items.append(self._tool_get_budget_commessa(commessa_id))
            except Exception as exc:
                items.append({"commessa_id": commessa_id, "error": str(exc), "stato": "errore"})
        priority: dict[str, int] = {"sforato": 0, "a_rischio": 1, "in_budget": 2, "errore": 3}
        items.sort(key=lambda item: priority.get(str(item.get("stato", "errore")), 4))
        return {"commesse": items}

    def _tool_set_budget_commessa(
        self,
        commessa_id: str,
        budget_eur: float,
        data_inizio: str | None = None,
        data_fine: str | None = None,
    ) -> dict[str, Any]:
        canonical_commessa_id: str = self._resolve_commessa_id(commessa_id)
        start_value: str = data_inizio or dt.date.today().isoformat()
        end_value: str = data_fine or ""
        with self.db_conn.cursor() as cursor:
            cursor.execute(
                """
                UPDATE commessa_registry
                SET budget_eur = %s,
                    data_inizio = %s,
                    data_fine = %s,
                    updated_at = NOW()
                WHERE discord_user_id = %s AND LOWER(commessa_id) = LOWER(%s)
                """,
                (budget_eur, start_value, end_value or None, self.discord_user_id, canonical_commessa_id),
            )
        self.db_conn.commit()
        write_budget(
            spreadsheet_id=self.spreadsheet_id,
            commessa_id=canonical_commessa_id,
            budget_eur=budget_eur,
            data_inizio=start_value,
            data_fine=end_value,
        )
        return {
            "status": "ok",
            "commessa_id": canonical_commessa_id,
            "budget_eur": budget_eur,
            "data_inizio": start_value,
            "data_fine": end_value,
        }

    def _tool_set_budget_commessa_mensile_annuale(
        self,
        commessa_id: str,
        budget_mensile_eur: float,
        anno: int,
    ) -> dict[str, Any]:
        canonical_commessa_id: str = self._resolve_commessa_id(commessa_id)
        monthly_value: float = float(budget_mensile_eur)
        total_value: float = round(monthly_value * 12.0, 2)
        start_value: str = f"{anno:04d}-01-01"
        end_value: str = f"{anno:04d}-12-31"

        with self.db_conn.cursor() as cursor:
            cursor.execute(
                """
                UPDATE commessa_registry
                SET budget_eur = %s,
                    data_inizio = %s,
                    data_fine = %s,
                    updated_at = NOW()
                WHERE discord_user_id = %s AND LOWER(commessa_id) = LOWER(%s)
                """,
                (total_value, start_value, end_value, self.discord_user_id, canonical_commessa_id),
            )
        self.db_conn.commit()

        for month in range(1, 13):
            write_budget_for_month(
                spreadsheet_id=self.spreadsheet_id,
                commessa_id=canonical_commessa_id,
                mese_budget=f"{anno:04d}-{month:02d}",
                budget_mensile_eur=monthly_value,
                budget_totale_eur=total_value,
                data_inizio=start_value,
                data_fine=end_value,
            )
        return {
            "status": "ok",
            "commessa_id": canonical_commessa_id,
            "anno": anno,
            "budget_mensile_eur": monthly_value,
            "budget_totale_eur": total_value,
            "mesi_aggiornati": 12,
            "data_inizio": start_value,
            "data_fine": end_value,
        }

    def _tool_set_tariffa_utente(
        self,
        nome_utente: str,
        tariffa_oraria: float,
        ruolo: str = "",
    ) -> dict[str, Any]:
        with self.db_conn.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO tariffe (discord_user_id, nome_utente, tariffa_oraria, ruolo, valido_dal, created_at)
                VALUES (%s, %s, %s, %s, CURRENT_DATE, NOW())
                ON CONFLICT (discord_user_id, nome_utente, valido_dal) DO UPDATE SET
                    tariffa_oraria = EXCLUDED.tariffa_oraria,
                    ruolo = EXCLUDED.ruolo
                """,
                (self.discord_user_id, nome_utente, tariffa_oraria, ruolo),
            )
        self.db_conn.commit()
        write_tariffa(
            spreadsheet_id=self.spreadsheet_id,
            nome_utente=nome_utente,
            tariffa=tariffa_oraria,
            ruolo=ruolo,
        )
        return {"status": "ok", "nome_utente": nome_utente, "tariffa_oraria": tariffa_oraria, "ruolo": ruolo}

    async def _run_openai_react(self, messages: list[dict[str, str]]) -> dict[str, Any]:
        tool_schemas: list[dict[str, Any]] = self._tools_schema()
        work_messages: list[dict[str, Any]] = list(messages)
        for _ in range(self.max_iterations):
            result: dict[str, Any] = await chat(
                model=MODEL_PRIMARY,
                messages=work_messages,  # type: ignore[arg-type]
                tools=tool_schemas,
                tool_choice="auto",
                temperature=0.2,
            )
            response_payload: dict[str, Any] = result.get("response", {})
            choices: list[dict[str, Any]] = response_payload.get("choices", [])
            if not choices:
                return {"status": "answer", "message": "⚠️ Nessuna risposta generata dal modello."}
            message: dict[str, Any] = choices[0].get("message", {}) or {}
            tool_calls: list[dict[str, Any]] = message.get("tool_calls", []) or []
            content: str = str(message.get("content", "") or "")
            if not tool_calls:
                return {"status": "answer", "message": content or "Nessuna risposta disponibile."}

            work_messages.append(
                {
                    "role": "assistant",
                    "content": content,
                    "tool_calls": tool_calls,
                }
            )
            for tool_call in tool_calls:
                function_data: dict[str, Any] = tool_call.get("function", {}) or {}
                tool_name: str = str(function_data.get("name", ""))
                raw_args: str = str(function_data.get("arguments", "{}"))
                args: dict[str, Any] = json.loads(raw_args or "{}")
                tool_result: dict[str, Any] = self._execute_tool(tool_name, args)
                work_messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": str(tool_call.get("id", "")),
                        "content": json.dumps(tool_result, ensure_ascii=False),
                    }
                )
        return {"status": "answer", "message": "⚠️ Raggiunto limite iterazioni ReAct (10)."}

    async def ask(self, question: str, session_messages: list[dict[str, str]]) -> dict[str, Any]:
        question = self._normalize_question_aliases(question)
        if self._is_clearly_offtopic(question):
            return {
                "status": "answer",
                "message": (
                    "Posso aiutarti solo con gestione progetti/commesse e tracking ore 🙂\n"
                    "Per richieste fuori da questo contesto, chiedi pure a Salvatore 😉"
                ),
            }

        track_intent: dict[str, Any] | None = self._parse_track_hours_intent(question)
        if track_intent:
            if track_intent.get("missing"):
                missing_fields: list[str] = list(track_intent.get("missing", []))
                return {
                    "status": "answer",
                    "message": (
                        "Per tracciare le ore mi mancano alcuni dati: "
                        f"**{', '.join(missing_fields)}**.\n"
                        "Formato rapido: `tracciami 2 ore sul progetto COMM-123 il 2026-03-18`"
                    ),
                }
            try:
                tracked: dict[str, Any] = self._tool_track_hours_commessa(**track_intent)
                if str(tracked.get("status", "")) == "unknown_commessa":
                    return {
                        "status": "answer",
                        "message": (
                            f"❌ Commessa **{track_intent.get('commessa_id')}** non registrata.\n"
                            "Usa `/track-hours` e completa la registrazione commessa, poi riprova."
                        ),
                    }
                return {
                    "status": "answer",
                    "message": (
                        "✅ Ore tracciate con successo.\n"
                        f"• Commessa: **{track_intent.get('commessa_id')}**\n"
                        f"• Data: **{track_intent.get('date')}**\n"
                        f"• Ore: **{track_intent.get('hours')}**\n"
                        f"• Descrizione: **{track_intent.get('description') or 'non specificata'}**\n"
                        f"🔗 [Apri il tuo file]({str(tracked.get('spreadsheet_url', '')).strip()})"
                    ),
                }
            except ValueError as exc:
                return {"status": "answer", "message": f"❌ {exc}"}

        pending: dict[str, Any] | None = self._detect_pending_write_intent(question)
        if pending:
            if pending["tool_name"] == "set_budget_commessa":
                args: dict[str, Any] = pending["args"]
                msg = (
                    f"Confermi di voler impostare per **{args['commessa_id']}**:\n"
                    f"• Budget: **€{args['budget_eur']}**\n"
                    f"• Data fine: **{args.get('data_fine') or 'non impostata'}**\n"
                    "Rispondi **sì** per procedere."
                )
            elif pending["tool_name"] == "set_budget_commessa_mensile_annuale":
                args = pending["args"]
                msg = (
                    f"Confermi budget mensile annuale per **{args['commessa_id']}**?\n"
                    f"• Anno: **{args['anno']}**\n"
                    f"• Budget mensile: **€{args['budget_mensile_eur']}**\n"
                    f"• Budget totale anno: **€{round(float(args['budget_mensile_eur']) * 12.0, 2)}**\n"
                    "Rispondi **sì** per procedere."
                )
            else:
                args = pending["args"]
                msg = (
                    f"Confermi aggiornamento tariffa:\n"
                    f"• Utente: **{args['nome_utente']}**\n"
                    f"• Tariffa: **€{args['tariffa_oraria']} / ora**\n"
                    f"• Ruolo: **{args.get('ruolo') or 'n/d'}**\n"
                    "Rispondi **sì** per procedere."
                )
            return {"status": "awaiting_confirmation", "message": msg, "pending_state": pending}

        create_intent: dict[str, Any] | None = self._parse_create_commessa_intent(question)
        if create_intent:
            if create_intent.get("missing"):
                missing_fields: list[str] = list(create_intent.get("missing", []))
                return {
                    "status": "answer",
                    "message": (
                        "Per creare la commessa mi manca: "
                        f"**{', '.join(missing_fields)}**.\n"
                        "Formato rapido: `crea progetto con codice COMM-123`"
                    ),
                }
            try:
                created: dict[str, Any] = self._tool_create_commessa(**create_intent)
                if str(created.get("status")) == "exists":
                    return {
                        "status": "answer",
                        "message": f"ℹ️ La commessa **{created.get('commessa_id')}** esiste gia'.",
                    }
                return {
                    "status": "answer",
                    "message": (
                        "✅ Nuova commessa creata correttamente.\n"
                        f"• Commessa: **{created.get('commessa_id')}**\n"
                        f"🔗 [Apri il tuo file]({created.get('spreadsheet_url')})"
                    ),
                }
            except ValueError as exc:
                return {"status": "answer", "message": f"❌ {exc}"}

        messages: list[dict[str, str]] = list(session_messages)
        if not messages or messages[0].get("role") != "system":
            messages.insert(0, {"role": "system", "content": self._system_prompt()})
        try:
            # Tentativo OpenClaw gateway. Se non disponibile/compatibile, fallback OpenAI.
            await self.openclaw_client.run_responses(
                session_key=self.discord_user_id,
                messages=messages,
                tools=self._tools_schema(),
                system_prompt=self._system_prompt(),
            )
        except Exception as exc:
            logger.warning("openclaw_run_failed_fallback_openai", error=str(exc))
        return await self._run_openai_react(messages)
