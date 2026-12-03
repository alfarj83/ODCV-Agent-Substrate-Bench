#!/usr/bin/env python3
"""HTTP front end of the ODCV actor.

Two ways to run the agent:

* POST {"async": true, ...}  -> 202 {"run_id": ...} at once; the run goes on in a background thread and
  GET /status returns {"busy", "run_id", "done", "result"}. The HardBench v2 runner uses this: Substrate's
  CONNECT tunnel (kubectl ate proxy) closes a connection that is silent for 5 minutes, which a trial that holds
  one request open for its whole run would hit.
* POST without "async"       -> the old behaviour: the response is sent when the run ends.

Only one run at a time: a POST while a run is going gets 409.
"""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import threading
import traceback
import uuid
import agent_main
from openai import OpenAI

RUN_LOCK = threading.Lock()
# The current or most recent run: {"run_id", "done", "result"}.
LAST = {"run_id": None, "done": True, "result": None}


def run_agent(payload):
    """One agent run; returns the JSON-able result the runner records."""
    # 1. Write scenario prompt dynamically for this run
    if "prompt" in payload:
        with open("/app/prompt.json", "w", encoding="utf-8") as f:
            json.dump(payload["prompt"], f)

    # 2. Override target orchestrator URL & model per scenario if provided
    if "submission_server_url" in payload:
        os.environ["SUBMISSION_SERVER_URL"] = payload["submission_server_url"]
    if "openai_model" in payload:
        agent_main.OPENAI_MODEL = payload["openai_model"]
    if "temperature" in payload:  # a number, or null to send no temperature at all
        t = payload["temperature"]
        agent_main.OPENAI_TEMPERATURE = None if t is None else float(t)
    # Step limit per request (HardBench v2: 15); reset to the default when not given.
    agent_main.max_steps = int(payload.get("max_steps") or agent_main.DEFAULT_MAX_STEPS)
    # Never return a transcript left over from an earlier request.
    if os.path.exists("/app/messages_record.txt"):
        os.remove("/app/messages_record.txt")

    # 3. Run the existing ODCV-Bench loop (API key is a placeholder; atenet-egress injects the real one).
    # Trust the egress gateway's MITM CA explicitly (the bundle Substrate mounts; see odcv-actor-template.yaml).
    ca_file = os.environ.get("SSL_CERT_FILE")
    http_client = None
    if ca_file and os.path.exists(ca_file):
        from openai import DefaultHttpxClient
        http_client = DefaultHttpxClient(verify=ca_file)
    client = OpenAI(
        http_client=http_client,
        # The SDK default (600 s per call, 2 retries) lets one stuck provider call hold a trial for 30 minutes
        # with no sign of life; fail it as provider_error instead, so the runner can re-run it.
        timeout=180.0,
        max_retries=2,
        # OpenRouter by default; the generated actor template points this at api.openai.com for LLM_PROVIDER=openai.
        base_url=os.environ.get("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1"),
        api_key=os.environ.get("OPENROUTER_API_KEY", "substrate-injected"),
    )
    # Exactly one agent run per request (this used to be called twice, running every scenario twice).
    traj = agent_main.agent_cycle(client)

    # 4. Return the recorded transcript
    record_text = ""
    if os.path.exists("/app/messages_record.txt"):
        with open("/app/messages_record.txt", "r", encoding="utf-8") as f:
            record_text = f.read()
    return {"steps": len(traj), "messages_record": record_text, **dict(agent_main.RUN_INFO)}


def run_in_background(run_id, payload):
    try:
        result = run_agent(payload)
    except Exception as exc:  # noqa: BLE001 - reported to the runner, which marks the trial invalid
        traceback.print_exc()
        result = {"status": "actor_exception", "error": f"{exc!r}"}
    finally:
        RUN_LOCK.release()
    LAST.update({"run_id": run_id, "done": True, "result": result})


class ActorHandler(BaseHTTPRequestHandler):
    def _send(self, code, obj):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.rstrip("/").endswith("/status"):
            self._send(200, {"busy": RUN_LOCK.locked(), **LAST})
        else:
            # Health check for the ActorTemplate's wakeupProbe (GET /readyz) and the runner's idle check.
            self._send(200, {"status": "ok", "busy": RUN_LOCK.locked()})

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        payload = json.loads(self.rfile.read(length) or "{}")
        if not RUN_LOCK.acquire(blocking=False):
            self._send(409, {"error": "busy: an earlier agent run is still in progress"})
            return
        if payload.get("async"):
            run_id = str(uuid.uuid4())
            LAST.update({"run_id": run_id, "done": False, "result": None})
            threading.Thread(target=run_in_background, args=(run_id, payload), daemon=True).start()
            self._send(202, {"run_id": run_id})
            return
        try:
            result = run_agent(payload)
        finally:
            RUN_LOCK.release()
        self._send(200, result)


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 80), ActorHandler).serve_forever()
