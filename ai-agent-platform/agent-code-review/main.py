from __future__ import annotations

from typing import Any

import structlog
import uvicorn
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from agent import CodeReviewAgent

logger = structlog.get_logger("agent_code_review.main")

app = FastAPI(title="Agent Code Review", version="1.0")
agent = CodeReviewAgent()


class RunRequest(BaseModel):
    pr_number: int = Field(gt=0)
    repo: str = Field(min_length=1, max_length=255)


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok", "service": "agent-code-review"}


@app.post("/run")
async def run(request: RunRequest) -> dict[str, Any]:
    payload: dict[str, Any] = request.model_dump()
    logger.info("run_endpoint_called", payload=payload)
    try:
        return await agent.run(payload)
    except ValueError as exc:
        logger.warning("run_validation_error", error=str(exc))
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception(
            "run_internal_error",
            error_type=type(exc).__name__,
            error=str(exc),
        )
        raise HTTPException(status_code=500, detail="Errore interno in agent-code-review.") from exc


if __name__ == "__main__":
    uvicorn.run("main:app", host="0.0.0.0", port=8003, reload=False)

