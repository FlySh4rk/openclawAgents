from __future__ import annotations

import json
import os
from typing import Any

import structlog

from openai_config import MODEL_PRIMARY, chat
from sample_diff import SAMPLE_DIFF

logger = structlog.get_logger("agent_code_review.agent")

SYSTEM_PROMPT: str = """
Sei un senior code reviewer. Analizza questo diff con approccio production-grade.
Restituisci SOLO JSON valido con questo schema:
{
  "issues": [
    {
      "severity": "critical|high|medium|low",
      "file": "path",
      "line": 123,
      "description": "problema",
      "fix": "correzione consigliata"
    }
  ],
  "summary": "breve sintesi"
}

Regole:
- Evidenzia bug, rischi di affidabilita', sicurezza e mantenibilita'.
- Segnala eccezioni troppo generiche, retry infiniti, mancanza test, type hints mancanti.
- Se una riga esatta non e' certa, usa la migliore stima nel contesto del diff.
""".strip()


class CodeReviewAgent:
    def __init__(self) -> None:
        self.demo_mode: bool = os.environ.get("DEMO_MODE", "true").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }

    def _select_diff(self, payload: dict[str, Any]) -> str:
        if self.demo_mode:
            return SAMPLE_DIFF
        provided_diff: str = str(payload.get("diff", "")).strip()
        if provided_diff:
            return provided_diff
        raise ValueError("DEMO_MODE=false richiede il campo 'diff' nel payload.")

    @staticmethod
    def _extract_content(response_payload: dict[str, Any]) -> str:
        try:
            choices: list[dict[str, Any]] = response_payload.get("choices", [])
            if not choices:
                return ""
            return str(choices[0].get("message", {}).get("content", "")).strip()
        except Exception:
            return ""

    @staticmethod
    def _safe_json_loads(text: str) -> dict[str, Any] | None:
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            # Fallback: estrae blocco JSON fra prima { e ultima }.
            start: int = text.find("{")
            end: int = text.rfind("}")
            if start == -1 or end == -1 or end <= start:
                return None
            candidate: str = text[start : end + 1]
            try:
                return json.loads(candidate)
            except json.JSONDecodeError:
                return None

    async def run(self, payload: dict[str, Any]) -> dict[str, Any]:
        pr_number: int = int(payload.get("pr_number", 0) or 0)
        repo: str = str(payload.get("repo", "")).strip()
        if pr_number <= 0:
            raise ValueError("pr_number deve essere maggiore di 0.")
        if not repo:
            raise ValueError("repo e' obbligatorio.")

        diff_text: str = self._select_diff(payload)
        logger.info(
            "code_review_started",
            pr_number=pr_number,
            repo=repo,
            demo_mode=self.demo_mode,
            diff_length=len(diff_text),
        )

        user_prompt: str = (
            f"Repository: {repo}\n"
            f"PR Number: {pr_number}\n"
            "Analizza questo diff:\n\n"
            f"{diff_text}\n\n"
            "Ricorda: risposta JSON con severita, file, riga, descrizione, fix."
        )

        llm_result: dict[str, Any] = await chat(
            model=MODEL_PRIMARY,
            temperature=0.1,
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
        )

        raw_response_payload: dict[str, Any] = llm_result.get("response", {})
        response_content: str = self._extract_content(raw_response_payload)
        parsed: dict[str, Any] | None = self._safe_json_loads(response_content)

        if not parsed:
            logger.warning("code_review_non_json_response", response_preview=response_content[:400])
            parsed = {
                "issues": [
                    {
                        "severity": "medium",
                        "file": "services/payment_service.py",
                        "line": 1,
                        "description": "Il modello non ha restituito JSON valido.",
                        "fix": "Rieseguire la review o applicare parsing robusto lato client.",
                    }
                ],
                "summary": "Risposta non parseabile in JSON.",
            }

        issues: list[dict[str, Any]] = parsed.get("issues", []) if isinstance(parsed, dict) else []
        logger.info(
            "code_review_completed",
            issues_count=len(issues),
            model=llm_result.get("model"),
            latency_ms=llm_result.get("latency_ms"),
        )

        return {
            "status": "ok",
            "pr_number": pr_number,
            "repo": repo,
            "demo_mode": self.demo_mode,
            "analysis": parsed,
            "usage": llm_result.get("usage", {}),
            "latency_ms": llm_result.get("latency_ms"),
        }

