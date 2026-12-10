"""Night Watch - ByteCity AI Hackathon (RUET CSE Fest 2K27), Mission 01."""
from __future__ import annotations

import json

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .engine import NightEngine

app = FastAPI(title="Night Watch", version="1.0.0")
engine = NightEngine()


@app.get("/health")
async def health() -> dict:
    return {"status": "ok"}


@app.post("/decide")
async def decide(request: Request):
    body = await request.body()
    try:
        raw = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JSONResponse(status_code=400, content={"error": "MALFORMED_JSON"})
    status, payload = await engine.decide(raw)
    return JSONResponse(status_code=status, content=payload)
