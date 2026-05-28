"""
Agent runner — executes student LangChain/agent code with a REAL LLM, safely.

Why this exists: the Judge0 sandbox has no langchain and no network, so it can't run
real agents. This service does: it has langchain installed and reaches an LLM — but the
real API key NEVER touches student code. Student code is given a per-run token + a base_url
pointing at THIS service's /proxy; the proxy validates the token, enforces a per-run call
cap, injects the real key, and forwards to DeepSeek (OpenAI-compatible).

Endpoints:
  POST /execute  {code, check?}  -> runs code (python+langchain), returns {passed, output, error}
  POST /proxy/v1/chat/completions -> key-injecting LLM proxy (student code hits this)
  GET  /health

Grading: LLM output is nondeterministic, so we DON'T do exact-match. Two modes:
  - "observe": no check -> just run and return output (passed = ran without error).
  - "structural" check: {"contains": "..."} or {"regex": "..."} or {"tool_called": "name"}
    evaluated against stdout (+ a printed tool-call trace), case-insensitive.

Security posture (see README): the key is proxy-only; runs are time-limited and the LLM
call count is capped per run; deploy with container CPU/mem limits and egress restricted
to this service. Use a SPEND-CAPPED DeepSeek key.
"""
import os, re, sys, json, time, uuid, subprocess, tempfile, shutil, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import urllib.request

# ── config ──────────────────────────────────────────────────────────────
PORT = int(os.environ.get("PORT", "8090"))
LLM_BASE = os.environ.get("LLM_BASE_URL", "https://api.deepseek.com/v1")
LLM_KEY = os.environ.get("LLM_API_KEY", "")          # the REAL key — server-side only
LLM_MODEL_ALLOW = set((os.environ.get("LLM_MODELS") or "deepseek-chat").split(","))
RUN_TIMEOUT_S = int(os.environ.get("RUN_TIMEOUT_S", "30"))   # LLM calls are slow
MAX_LLM_CALLS_PER_RUN = int(os.environ.get("MAX_LLM_CALLS_PER_RUN", "6"))
# Shared secret the caller (the edge function) sends on /execute. If unset, /execute
# is OPEN — only acceptable for local dev. Set it in any internet-reachable deploy.
EXEC_TOKEN = os.environ.get("EXECUTE_AUTH_TOKEN", "")
SELF_BASE = f"http://127.0.0.1:{PORT}/proxy/v1"      # what student code talks to

# token -> remaining LLM calls (a run may make a few calls; capped to limit cost/abuse)
_runs: dict[str, int] = {}
_lock = threading.Lock()


def _json(handler, code, obj):
    body = json.dumps(obj).encode()
    handler.send_response(code)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def run_code(code: str, check: dict | None):
    token = uuid.uuid4().hex
    with _lock:
        _runs[token] = MAX_LLM_CALLS_PER_RUN
    workdir = tempfile.mkdtemp(prefix="run-")
    try:
        with open(os.path.join(workdir, "main.py"), "w", encoding="utf-8") as f:
            f.write(code)
        env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": workdir,
            # langchain_openai / openai read these; the key is a DUMMY run-token,
            # and the base_url points at our proxy — the real key stays server-side.
            "OPENAI_API_KEY": token,
            "OPENAI_BASE_URL": SELF_BASE,
            "OPENAI_API_BASE": SELF_BASE,  # older openai client name
        }
        try:
            proc = subprocess.run(
                [sys.executable, "main.py"],
                cwd=workdir, env=env, capture_output=True, text=True,
                timeout=RUN_TIMEOUT_S,
            )
            out, err, timed = proc.stdout, proc.stderr, False
        except subprocess.TimeoutExpired as e:
            out = (e.stdout or b"").decode() if isinstance(e.stdout, bytes) else (e.stdout or "")
            err = f"Execution timed out ({RUN_TIMEOUT_S}s limit)"
            timed = True
        ran_ok = (not timed) and (not err.strip() or "Traceback" not in err)
        passed, feedback = grade(out, err, ran_ok, check)
        return {"passed": passed, "output": out[:8000], "error": err[:2000], "feedback": feedback}
    finally:
        with _lock:
            _runs.pop(token, None)
        shutil.rmtree(workdir, ignore_errors=True)


def grade(out: str, err: str, ran_ok: bool, check: dict | None):
    if not ran_ok:
        return False, (err.strip().splitlines()[-1] if err.strip() else "Execution failed")
    if not check:                       # "observe" mode — ran without error = pass
        return True, "Ran successfully."
    hay = out.lower()
    if "contains" in check and check["contains"].lower() not in hay:
        return False, f"Expected output to contain: {check['contains']}"
    if "regex" in check and not re.search(check["regex"], out, re.I | re.S):
        return False, "Output did not match the expected pattern."
    if "tool_called" in check and f"tool:{check['tool_called']}".lower() not in hay:
        return False, f"Expected the agent to call tool: {check['tool_called']}"
    return True, "Looks correct."


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):  # quiet
        pass

    def do_GET(self):
        if self.path == "/health":
            return _json(self, 200, {"status": "ok"})
        _json(self, 404, {"error": "not found"})

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw or b"{}")
        except Exception:
            return _json(self, 400, {"error": "invalid json"})

        if self.path == "/execute":
            if EXEC_TOKEN:
                auth = self.headers.get("Authorization", "")
                provided = auth[7:] if auth.startswith("Bearer ") else ""
                if provided != EXEC_TOKEN:
                    return _json(self, 401, {"error": "unauthorized"})
            code = body.get("code")
            if not code:
                return _json(self, 400, {"error": "code required"})
            try:
                return _json(self, 200, run_code(code, body.get("check")))
            except Exception as e:
                return _json(self, 500, {"error": str(e)})

        if self.path == "/proxy/v1/chat/completions":
            return self.proxy_llm(body)

        _json(self, 404, {"error": "not found"})

    def proxy_llm(self, body):
        # validate the per-run token + enforce the call cap
        auth = self.headers.get("Authorization", "")
        token = auth.split(" ", 1)[1] if auth.startswith("Bearer ") else ""
        with _lock:
            remaining = _runs.get(token)
            if remaining is None:
                return _json(self, 401, {"error": {"message": "invalid run token"}})
            if remaining <= 0:
                return _json(self, 429, {"error": {"message": "LLM call cap reached for this run"}})
            _runs[token] = remaining - 1
        model = body.get("model", "")
        if LLM_MODEL_ALLOW and model not in LLM_MODEL_ALLOW:
            body["model"] = next(iter(LLM_MODEL_ALLOW))  # force an allowed model
        # inject the REAL key and forward to the LLM
        req = urllib.request.Request(
            f"{LLM_BASE}/chat/completions",
            data=json.dumps(body).encode(),
            headers={"Authorization": f"Bearer {LLM_KEY}", "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=RUN_TIMEOUT_S) as r:
                data = r.read()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except Exception as e:
            _json(self, 502, {"error": {"message": f"llm upstream: {e}"}})


if __name__ == "__main__":
    if not LLM_KEY:
        print("WARNING: LLM_API_KEY not set - /proxy will fail.", file=sys.stderr)
    if not EXEC_TOKEN:
        print("WARNING: EXECUTE_AUTH_TOKEN not set - /execute is OPEN (dev only).", file=sys.stderr)
    print(f"agent-runner on :{PORT} -> {LLM_BASE} (cap {MAX_LLM_CALLS_PER_RUN}/run, {RUN_TIMEOUT_S}s)")
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
