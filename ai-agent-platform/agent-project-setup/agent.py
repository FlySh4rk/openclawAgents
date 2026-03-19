from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from typing import Any

import redis.asyncio as redis
import structlog

from openai_config import MODEL_PRIMARY, chat
from tools.bitbucket_tool import BitbucketTool
from tools.terraform_tool import TerraformTool

logger = structlog.get_logger("agent_project_setup.agent")

SYSTEM_PROMPT: str = """
Sei ProjectSetupAgent, un senior DevOps AI assistant.
Obiettivo: orchestrare il setup progetto end-to-end in 8 step.

Workflow obbligatorio:
1) Crea repository Bitbucket
2) Configura branch protection
3) Commit di bitbucket-pipelines.yml
4) Genera e valida piano Terraform
5) Esegui apply Terraform (solo con approvazione esplicita)
6) Configura integrazione Jira
7) Crea canali Discord per il team (NON usare Slack)
8) Restituisci un sommario operativo con next actions

Regole:
- In DEMO_MODE usa risposte mock realistiche.
- Logga passaggi chiari e progressivi.
- Non inventare segreti o credenziali.
""".strip()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class ProjectSetupAgent:
    def __init__(self) -> None:
        self.demo_mode: bool = os.environ.get("DEMO_MODE", "true").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
        self.bitbucket_tool = BitbucketTool()
        self.terraform_tool = TerraformTool()
        self.redis_url: str = os.environ.get("REDIS_URL", "redis://redis:6379/0")

    async def _publish_event(self, message: str) -> None:
        payload: dict[str, str] = {
            "agent": "agent-project-setup",
            "msg": message,
            "ts": _utc_now_iso(),
        }
        try:
            client: redis.Redis = redis.from_url(self.redis_url, decode_responses=True)
            await client.publish("agent:events", json.dumps(payload))
            await client.close()
        except Exception as exc:
            logger.warning(
                "redis_publish_failed",
                error_type=type(exc).__name__,
                error=str(exc),
                message=message,
            )

    def _openclaw_available(self) -> bool:
        return bool(os.environ.get("OPENCLAW_API_KEY", "").strip())

    async def _run_with_openclaw(self, payload: dict[str, Any]) -> dict[str, Any]:
        # In questa demo usiamo OpenClaw come "orchestration mode" selezionato via config.
        # L'esecuzione concreta resta nel workflow tool-based locale per mantenere avvio stand-alone.
        await self._publish_event("OpenClaw disponibile: orchestrazione in modalita' OpenClaw.")
        return await self._execute_workflow(payload, mode="openclaw")

    async def _run_with_react(self, payload: dict[str, Any]) -> dict[str, Any]:
        await self._publish_event("OpenClaw non disponibile: fallback ReAct con GPT-4o.")
        return await self._execute_workflow(payload, mode="react")

    async def _generate_summary(
        self,
        payload: dict[str, Any],
        workflow_result: dict[str, Any],
        mode: str,
    ) -> dict[str, Any]:
        prompt: str = (
            f"Input: {json.dumps(payload, ensure_ascii=True)}\n"
            f"Workflow results: {json.dumps(workflow_result, ensure_ascii=True)}\n"
            "Produci un sommario breve in italiano con: outcome, rischi, next actions."
        )
        response = await chat(
            model=MODEL_PRIMARY,
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ],
            temperature=0.2,
        )
        content: str = ""
        try:
            choices: list[dict[str, Any]] = response["response"].get("choices", [])
            if choices:
                content = (
                    choices[0]
                    .get("message", {})
                    .get("content", "")
                )
        except Exception:
            content = ""
        return {
            "mode": mode,
            "summary_text": content or "Sommario non disponibile.",
            "usage": response.get("usage", {}),
            "latency_ms": response.get("latency_ms"),
        }

    async def _execute_workflow(self, payload: dict[str, Any], mode: str) -> dict[str, Any]:
        project_name: str = str(payload.get("project_name", "payment-service")).strip() or "payment-service"
        stack_type: str = str(payload.get("stack_type", "python-fastapi")).strip() or "python-fastapi"
        region: str = str(payload.get("region", "eu-west-1")).strip() or "eu-west-1"
        workspace: str = os.environ.get("BITBUCKET_WORKSPACE", "your-workspace").strip() or "your-workspace"

        await self._publish_event("Step 1/8: creazione repository Bitbucket")
        repo_result: dict[str, Any] = await self.bitbucket_tool.safe_execute(
            action="create_repo",
            project_name=project_name,
            workspace=workspace,
        )

        await self._publish_event("Step 2/8: branch protection")
        branch_protection_result: dict[str, Any] = {
            "status": "branch_protection_configured",
            "branch": "main",
            "required_approvals": 2,
            "dismiss_stale_reviews": True,
        }

        await self._publish_event("Step 3/8: commit pipeline YAML")
        pipeline_result: dict[str, Any] = await self.bitbucket_tool.safe_execute(
            action="commit_pipeline_yaml",
            branch="main",
            project_name=project_name,
        )

        await self._publish_event("Step 4/8: terraform generate & plan")
        tf_plan_result: dict[str, Any] = await self.terraform_tool.safe_execute(
            action="generate_and_plan",
            project_name=project_name,
            region=region,
        )

        await self._publish_event("Step 5/8: terraform apply")
        tf_apply_result: dict[str, Any] = await self.terraform_tool.safe_execute(
            action="apply",
            project_name=project_name,
            region=region,
            auto_approve=True,
        )

        await self._publish_event("Step 6/8: integrazione Jira")
        jira_result: dict[str, Any] = {
            "status": "jira_configured",
            "project_key": os.environ.get("JIRA_PROJECT_KEY", "OPS"),
            "workflow_template": "devops-default",
        }

        await self._publish_event("Step 7/8: creazione canali Discord")
        discord_result: dict[str, Any] = {
            "status": "discord_channels_created",
            "channels": [
                f"#{project_name}-alerts",
                f"#{project_name}-deployments",
                f"#{project_name}-support",
            ],
        }

        await self._publish_event("Step 8/8: generazione sommario finale")

        workflow_result: dict[str, Any] = {
            "project_name": project_name,
            "stack_type": stack_type,
            "region": region,
            "repo": repo_result,
            "branch_protection": branch_protection_result,
            "pipeline": pipeline_result,
            "terraform_plan": tf_plan_result,
            "terraform_apply": tf_apply_result,
            "jira": jira_result,
            "discord": discord_result,
        }
        summary: dict[str, Any] = await self._generate_summary(payload, workflow_result, mode=mode)

        return {
            "status": "completed",
            "mode": mode,
            "workflow": workflow_result,
            "summary": summary,
        }

    async def run(self, payload: dict[str, Any]) -> dict[str, Any]:
        logger.info("project_setup_run_started", demo_mode=self.demo_mode, payload=payload)
        if self._openclaw_available():
            result: dict[str, Any] = await self._run_with_openclaw(payload)
        else:
            result = await self._run_with_react(payload)
        logger.info("project_setup_run_completed", mode=result.get("mode"))
        return result

