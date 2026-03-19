from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from typing import Any

import redis.asyncio as redis
import structlog

from base_tool import BaseTool

logger = structlog.get_logger("agent_project_setup.bitbucket_tool")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class BitbucketTool(BaseTool):
    name = "bitbucket_tool"
    description = "Tool per simulare operazioni Bitbucket nel setup progetto."
    parameters_schema = {
        "type": "object",
        "properties": {
            "action": {"type": "string"},
            "project_name": {"type": "string"},
            "workspace": {"type": "string"},
            "branch": {"type": "string"},
            "key": {"type": "string"},
            "value": {"type": "string"},
            "secured": {"type": "boolean"},
            "env_name": {"type": "string"},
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
        await self._publish_event(f"Bitbucket action reale richiesta: {action}")
        return {
            "status": "not_implemented",
            "action": action,
            "message": "Modalita' reale Bitbucket non implementata in questa demo.",
        }

    async def _mock_execute(self, **kwargs: Any) -> dict[str, Any]:
        action: str = str(kwargs.get("action", "")).strip()
        if not action:
            raise ValueError("Parametro 'action' obbligatorio.")

        await asyncio.sleep(1.5)
        await self._publish_event(f"Bitbucket: esecuzione mock action={action}")

        project_name: str = str(kwargs.get("project_name", "demo-project")).strip() or "demo-project"
        workspace: str = str(kwargs.get("workspace", "your-workspace")).strip() or "your-workspace"
        branch: str = str(kwargs.get("branch", "main")).strip() or "main"
        key: str = str(kwargs.get("key", "")).strip()
        secured: bool = bool(kwargs.get("secured", True))
        env_name: str = str(kwargs.get("env_name", "dev")).strip() or "dev"

        if action == "create_repo":
            result: dict[str, Any] = {
                "status": "repo_created",
                "repo": project_name,
                "clone_url": f"git@bitbucket.org:{workspace}/{project_name}.git",
            }
        elif action == "commit_pipeline_yaml":
            result = {"status": "pipeline_committed", "branch": branch}
        elif action == "set_repo_variable":
            result = {"variable": key, "secured": secured}
        elif action == "create_environment":
            result = {"environment": env_name, "uuid": "mock-uuid-xxx"}
        else:
            raise ValueError(f"Azione Bitbucket non supportata: {action}")

        logger.info("bitbucket_mock_completed", action=action, result=result)
        return result

