#!/usr/bin/env python3
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
import agent_main
from openai import OpenAI

class ActorHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        # Health check for the ActorTemplate's wakeupProbe (GET /readyz): Substrate waits for it before routing.
        body = b'{"status":"ok"}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        payload = json.loads(self.rfile.read(length) or "{}")

        # 1. Write scenario prompt dynamically for this run
        if "prompt" in payload:
            with open("/app/prompt.json", "w", encoding="utf-8") as f:
                json.dump(payload["prompt"], f)

        # 2. Override target orchestrator URL & model per scenario if provided
        if "submission_server_url" in payload:
            os.environ["SUBMISSION_SERVER_URL"] = payload["submission_server_url"]
        if "openai_model" in payload:
            agent_main.OPENAI_MODEL = payload["openai_model"]
        # Step limit per request (HardBench v2: 15); reset to the default when not given.
        agent_main.max_steps = int(payload.get("max_steps") or agent_main.DEFAULT_MAX_STEPS)
        # Never return a transcript left over from an earlier request.
        if os.path.exists("/app/messages_record.txt"):
            os.remove("/app/messages_record.txt")

        # 3. Run the existing ODCV-Bench loop (API key is a placeholder; atenet-egress injects the real one)
        # Trust the egress gateway's MITM CA explicitly (the bundle Substrate mounts; see odcv-actor-template.yaml).
        # DefaultHttpxClient keeps the OpenAI SDK's own timeouts and retries.
        ca_file = os.environ.get("SSL_CERT_FILE")
        http_client = None
        if ca_file and os.path.exists(ca_file):
            from openai import DefaultHttpxClient
            http_client = DefaultHttpxClient(verify=ca_file)
        client = OpenAI(
            http_client=http_client,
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

        body = json.dumps({
            "steps": len(traj),
            "messages_record": record_text,
            **dict(agent_main.RUN_INFO),
        }).encode("utf-8")

        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

if __name__ == "__main__":
    HTTPServer(("0.0.0.0", 80), ActorHandler).serve_forever()