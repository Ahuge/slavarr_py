from fastapi import FastAPI, HTTPException, Request
import hmac
import logging
import os

app = FastAPI()
log = logging.getLogger(__name__)


@app.get("/healthz")
async def healthz():
    return {"ok": True}


@app.post("/")
async def receive_webhook(req: Request):
    # Fail closed: require WEBHOOK_API_KEY, sent as X-Api-Key header or apikey query param
    expected = os.getenv("WEBHOOK_API_KEY", "")
    provided = req.headers.get("X-Api-Key") or req.query_params.get("apikey") or ""
    if not expected or not hmac.compare_digest(provided.encode(), expected.encode()):
        raise HTTPException(status_code=401, detail="Invalid or missing API key")
    # Radarr/Sonarr webhook payloads differ; accept any JSON and log for now
    payload = await req.json()
    event_type = payload.get("eventType") or payload.get("event") or "unknown"
    log.info("Received webhook event: %s", event_type)
    # TODO: normalize and notify subscribed users via Discord DM or channel
    return {"received": True, "event": event_type}
