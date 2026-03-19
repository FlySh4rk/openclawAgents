from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from typing import Any

import redis.asyncio as redis
import structlog

from base_tool import BaseTool

logger = structlog.get_logger("agent_project_setup.terraform_tool")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class TerraformTool(BaseTool):
    name = "terraform_tool"
    description = "Tool per simulare Terraform plan/apply nel setup progetto."
    parameters_schema = {
        "type": "object",
        "properties": {
            "action": {"type": "string"},
            "project_name": {"type": "string"},
            "region": {"type": "string"},
            "auto_approve": {"type": "boolean"},
        },
        "required": ["action"],
    }

    async def _publish_event(self, message: str) -> None:
        redis_url: str = __import__("os").environ.get("REDIS_URL", "redis://redis:6379/0")
        payload: dict[str, str] = {
            "agent": "agent-project-setup",
            "msg": message,
            "ts": _utc_now_iso(),
        }
        try:
            client: redis.Redis = redis.from_url(redis_url, decode_responses=True)
            await client.publish("agent:events", json.dumps(payload))
            await client.close()
        except Exception as exc:
            logger.warning(
                "redis_publish_failed",
                error_type=type(exc).__name__,
                error=str(exc),
                message=message,
            )

    async def _real_execute(self, **kwargs: Any) -> dict[str, Any]:
        action: str = str(kwargs.get("action", "")).strip()
        if not action:
            raise ValueError("Parametro 'action' obbligatorio.")
        await self._publish_event(f"Terraform action reale richiesta: {action}")
        return {
            "status": "not_implemented",
            "action": action,
            "message": "Modalita' reale Terraform non implementata in questa demo.",
        }

    async def _mock_execute(self, **kwargs: Any) -> dict[str, Any]:
        action: str = str(kwargs.get("action", "")).strip()
        if not action:
            raise ValueError("Parametro 'action' obbligatorio.")

        project_name: str = str(kwargs.get("project_name", "PROJECT")).upper()
        await asyncio.sleep(1.5)
        await self._publish_event(f"Terraform: esecuzione mock action={action}")

        if action == "generate_and_plan":
            result: dict[str, Any] = {
                "status": "plan_ready",
                "plan_output": (
                    "Plan: 8 to add, 0 to change, 0 to destroy.\n\nResources:\n"
                    "  + aws_vpc.main\n"
                    "  + aws_ecs_cluster.main\n"
                    "  + aws_ecr_repository.app\n"
                    "  + aws_secretsmanager_secret.app\n"
                    "  + aws_subnet.private[0]\n"
                    "  + aws_subnet.private[1]\n"
                    "  + aws_subnet.public[0]\n"
                    "  + aws_subnet.public[1]"
                ),
            }
        elif action == "apply":
            auto_approve: bool = bool(kwargs.get("auto_approve", False))
            if not auto_approve:
                raise ValueError("Per apply e' richiesto auto_approve=true.")
            result = {
                "status": "applied",
                "outputs": {
                    "cluster_arn": f"arn:aws:ecs:eu-west-1:123456789:cluster/{project_name}-dev",
                    "ecr_url": f"123456789.dkr.ecr.eu-west-1.amazonaws.com/{project_name}-dev",
                },
            }
        else:
            raise ValueError(f"Azione Terraform non supportata: {action}")

        logger.info("terraform_mock_completed", action=action, result=result)
        return result

