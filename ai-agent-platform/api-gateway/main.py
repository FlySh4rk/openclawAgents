from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime, timezone
from typing import Any, AsyncGenerator

import httpx
import redis.asyncio as redis
import structlog
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from sse_starlette.sse import EventSourceResponse

logger = structlog.get_logger("api_gateway")

REDIS_URL: str = os.environ.get("REDIS_URL", "redis://redis:6379/0")
AGENT_SETUP_URL: str = os.environ.get("AGENT_SETUP_URL", "http://agent-project-setup:8002")
AGENT_REVIEW_URL: str = os.environ.get("AGENT_REVIEW_URL", "http://agent-code-review:8003")
AGENT_TRACKING_URL: str = os.environ.get("AGENT_TRACKING_URL", "http://agent-time-tracking:8001")

SERVICE_VERSION: str = "1.0"
REDIS_CHANNEL: str = "agent:events"

app = FastAPI(title="AI Agent Platform Gateway", version=SERVICE_VERSION)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "http://localhost",
        "http://127.0.0.1",
    ],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


class SetupProjectRequest(BaseModel):
    project_name: str = Field(min_length=1, max_length=200)
    stack_type: str = Field(min_length=1, max_length=100)
    region: str = Field(min_length=1, max_length=100)


class CodeReviewRequest(BaseModel):
    pr_number: int
    repo: str = Field(min_length=1, max_length=255)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


async def _check_agent_health(agent_name: str, health_url: str) -> dict[str, Any]:
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            response: httpx.Response = await client.get(health_url)
        return {
            "name": agent_name,
            "url": health_url,
            "online": response.status_code == 200,
            "status_code": response.status_code,
        }
    except Exception as exc:
        logger.warning(
            "agent_health_check_failed",
            agent=agent_name,
            url=health_url,
            error_type=type(exc).__name__,
            error=str(exc),
        )
        return {
            "name": agent_name,
            "url": health_url,
            "online": False,
            "status_code": None,
            "error": str(exc),
        }


async def _forward_json_request(url: str, payload: dict[str, Any]) -> dict[str, Any]:
    try:
        async with httpx.AsyncClient(timeout=90.0) as client:
            response: httpx.Response = await client.post(url, json=payload)
        if response.status_code >= 400:
            raise HTTPException(
                status_code=response.status_code,
                detail=f"Downstream error from {url}: {response.text}",
            )
        return response.json()
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception(
            "downstream_request_failed",
            url=url,
            error_type=type(exc).__name__,
            error=str(exc),
        )
        raise HTTPException(status_code=502, detail=f"Failed to reach downstream service: {url}") from exc


async def _redis_event_stream() -> AsyncGenerator[dict[str, str], None]:
    redis_client: redis.Redis = redis.from_url(REDIS_URL, decode_responses=False)
    pubsub: redis.client.PubSub = redis_client.pubsub()
    await pubsub.subscribe(REDIS_CHANNEL)
    logger.info("redis_sse_subscribed", channel=REDIS_CHANNEL)
    try:
        while True:
            message: dict[str, Any] | None = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
            if message is None:
                await asyncio.sleep(0.1)
                continue
            raw_data: Any = message.get("data")
            payload: dict[str, Any]
            if isinstance(raw_data, bytes):
                raw_text: str = raw_data.decode("utf-8", errors="replace")
            else:
                raw_text = str(raw_data)
            try:
                payload = json.loads(raw_text)
            except json.JSONDecodeError:
                payload = {"agent": "unknown", "msg": raw_text, "ts": utc_now_iso()}
            event_payload: dict[str, str] = {
                "agent": str(payload.get("agent", "unknown")),
                "msg": str(payload.get("msg", "")),
                "ts": str(payload.get("ts", utc_now_iso())),
            }
            yield {"event": "log", "data": json.dumps(event_payload)}
    finally:
        await pubsub.unsubscribe(REDIS_CHANNEL)
        await pubsub.close()
        await redis_client.close()
        logger.info("redis_sse_unsubscribed", channel=REDIS_CHANNEL)


@app.get("/health")
async def health() -> dict[str, Any]:
    agent_names: list[str] = [
        "agent-time-tracking",
        "agent-project-setup",
        "agent-code-review",
    ]
    return {
        "status": "ok",
        "version": SERVICE_VERSION,
        "agents": agent_names,
    }


@app.get("/events")
async def events() -> EventSourceResponse:
    return EventSourceResponse(_redis_event_stream())


@app.post("/setup-project")
async def setup_project(request: SetupProjectRequest) -> EventSourceResponse:
    async def stream() -> AsyncGenerator[dict[str, str], None]:
        downstream_url: str = f"{AGENT_SETUP_URL}/run"
        input_payload: dict[str, Any] = request.model_dump()
        logger.info("setup_project_started", downstream_url=downstream_url, payload=input_payload)

        yield {
            "event": "log",
            "data": json.dumps(
                {"agent": "api-gateway", "msg": "Setup project avviato", "ts": utc_now_iso()}
            ),
        }

        task: asyncio.Task[dict[str, Any]] = asyncio.create_task(_forward_json_request(downstream_url, input_payload))

        redis_client: redis.Redis = redis.from_url(REDIS_URL, decode_responses=False)
        pubsub: redis.client.PubSub = redis_client.pubsub()
        await pubsub.subscribe(REDIS_CHANNEL)
        try:
            while not task.done():
                message: dict[str, Any] | None = await pubsub.get_message(
                    ignore_subscribe_messages=True, timeout=1.0
                )
                if message is None:
                    heartbeat: dict[str, str] = {
                        "agent": "api-gateway",
                        "msg": "In attesa aggiornamenti agent...",
                        "ts": utc_now_iso(),
                    }
                    yield {"event": "log", "data": json.dumps(heartbeat)}
                    continue
                raw_data: Any = message.get("data")
                if isinstance(raw_data, bytes):
                    raw_text = raw_data.decode("utf-8", errors="replace")
                else:
                    raw_text = str(raw_data)
                try:
                    payload: dict[str, Any] = json.loads(raw_text)
                except json.JSONDecodeError:
                    payload = {"agent": "unknown", "msg": raw_text, "ts": utc_now_iso()}
                normalized: dict[str, str] = {
                    "agent": str(payload.get("agent", "unknown")),
                    "msg": str(payload.get("msg", "")),
                    "ts": str(payload.get("ts", utc_now_iso())),
                }
                yield {"event": "log", "data": json.dumps(normalized)}

            result: dict[str, Any] = await task
            yield {
                "event": "result",
                "data": json.dumps({"agent": "agent-project-setup", "msg": result, "ts": utc_now_iso()}),
            }
            logger.info("setup_project_completed")
        except HTTPException as exc:
            error_payload: dict[str, str] = {
                "agent": "api-gateway",
                "msg": f"Errore downstream: {exc.detail}",
                "ts": utc_now_iso(),
            }
            yield {"event": "error", "data": json.dumps(error_payload)}
            logger.warning("setup_project_downstream_http_error", detail=exc.detail)
        except Exception as exc:
            error_payload = {
                "agent": "api-gateway",
                "msg": f"Errore interno: {exc}",
                "ts": utc_now_iso(),
            }
            yield {"event": "error", "data": json.dumps(error_payload)}
            logger.exception("setup_project_failed", error_type=type(exc).__name__, error=str(exc))
        finally:
            await pubsub.unsubscribe(REDIS_CHANNEL)
            await pubsub.close()
            await redis_client.close()

    return EventSourceResponse(stream())


@app.post("/code-review")
async def code_review(request: CodeReviewRequest) -> dict[str, Any]:
    downstream_url: str = f"{AGENT_REVIEW_URL}/run"
    payload: dict[str, Any] = request.model_dump()
    logger.info("code_review_requested", downstream_url=downstream_url, payload=payload)
    return await _forward_json_request(downstream_url, payload)


@app.get("/agents")
async def agents_status() -> dict[str, Any]:
    checks: list[tuple[str, str]] = [
        ("agent-time-tracking", f"{AGENT_TRACKING_URL}/health"),
        ("agent-project-setup", f"{AGENT_SETUP_URL}/health"),
        ("agent-code-review", f"{AGENT_REVIEW_URL}/health"),
    ]
    results: list[dict[str, Any]] = await asyncio.gather(
        *[_check_agent_health(name, url) for name, url in checks]
    )
    return {
        "status": "ok",
        "agents": results,
        "checked_at": utc_now_iso(),
    }

