# agent-runner

Executes student **LangChain / agent** code against a **real LLM**, with the API key kept
server-side. This is a separate runtime from the Judge0 sandbox (which has no langchain and
no network); Judge0 stays for pure-code exercises, this handles agent/LLM exercises.

## How the key stays safe

```
student code  --(OPENAI_BASE_URL=this /proxy, OPENAI_API_KEY=per-run token)-->  /proxy
   /proxy  --(injects the REAL DeepSeek key, enforces per-run call cap)-->  DeepSeek API
```

Student code never receives the real key — only a short-lived per-run token. Even if the
code prints its whole environment, it leaks nothing usable. The proxy caps LLM calls per
run (`MAX_LLM_CALLS_PER_RUN`) and forces an allowed model.

DeepSeek is OpenAI-compatible, so student code uses LangChain 1.x normally — `base_url` and
the key come from env (set to the proxy by this service):
```python
from langchain.agents import create_agent      # LangChain 1.x API
from langchain_openai import ChatOpenAI

llm = ChatOpenAI(model="deepseek-chat")          # reads OPENAI_BASE_URL/OPENAI_API_KEY (the proxy)

def add(a: int, b: int) -> int:
    """Add two numbers."""
    return a + b

agent = create_agent(model=llm, tools=[add])
result = agent.invoke({"messages": [{"role": "user", "content": "احسب 21 + 21"}]})
print(result["messages"][-1].text)
```

## API

- `POST /execute` `{ "code": "...", "check": {...}? }` →
  `{ "passed": bool, "output": str, "error": str, "feedback": str }`
  - **observe** mode (no `check`): passes if the code ran without error.
  - **structural** `check` (LLM output is nondeterministic — no exact match):
    `{"contains":"42"}`, `{"regex":"..."}`, or `{"tool_called":"calculator"}` (the lesson's
    code should `print(f"tool:{name}")` when a tool runs, so the trace is checkable).
- `POST /proxy/v1/chat/completions` — OpenAI-compatible LLM proxy (student code only).
- `GET /health`.

## Env vars

| var | meaning |
|---|---|
| `LLM_API_KEY` | the **real** DeepSeek key (server-side only) — use a **spend-capped** key |
| `EXECUTE_AUTH_TOKEN` | shared secret the caller sends on `/execute` (`Bearer …`). Unset = `/execute` is OPEN (dev only) |
| `LLM_BASE_URL` | default `https://api.deepseek.com/v1` |
| `LLM_MODELS` | allowed models, comma-sep (default `deepseek-chat`) |
| `RUN_TIMEOUT_S` | per-run wall-clock limit (default 30) |
| `MAX_LLM_CALLS_PER_RUN` | LLM-call cap per run (default 6) |
| `PORT` | default 8090 |

## Deploy — Hostinger VPS via Dockge (chosen path)

Runs as its own container **alongside** Judge0 (not on the Judge0 box's runtime) so Judge0
stays network-isolated. Steps:

1. **Get the files onto the VPS.** Create a stack dir and put this folder's files in it
   (`Dockerfile`, `app.py`, `requirements.txt`, `compose.yaml`, `.env`):
   ```bash
   mkdir -p /opt/stacks/agent-runner    # Dockge's default stacks dir
   # copy the agent-runner/ files here (scp, or git clone the repo and copy)
   ```
2. **Configure secrets:** `cp .env.example .env` and fill in:
   - `LLM_API_KEY` — a **dedicated, spend-capped** DeepSeek key.
   - `EXECUTE_AUTH_TOKEN` — `openssl rand -hex 32` (the edge function sends this).
3. **Deploy from Dockge:** open Dockge → the `agent-runner` stack appears → **Deploy**
   (Dockge runs `docker compose up -d --build`). Watch logs; the startup line prints the cap/timeout.
4. **Smoke test (on the box):**
   ```bash
   curl -s localhost:8090/health                                  # {"status":"ok"}
   curl -s -X POST localhost:8090/execute -H "Authorization: Bearer $EXECUTE_AUTH_TOKEN" \
     -H 'Content-Type: application/json' -d '{"code":"print(1+1)"}'   # {"passed":true,...}
   ```
5. **Expose via Traefik:** `compose.yaml` already carries Traefik labels — fill its 4
   placeholders (hostname, entrypoint, certresolver, external network) to match `traefik-luku`.
   Easiest: copy the exact network/entrypoint/certresolver values from the Judge0 stack's labels.
   TLS is then automatic.
6. **Wire the app:** set Supabase secrets (`AGENT_RUNNER_URL=https://agent.<domain>`,
   `AGENT_RUNNER_TOKEN=<EXECUTE_AUTH_TOKEN>`) and route `agent` exercises in the `run-code`
   edge function to this `/execute` (see integration TODO below).

Local test (no Dockge): `docker compose up --build` with a `.env`, or
`docker build -t agent-runner . && docker run --env-file .env -p 8090:8090 agent-runner`.

## Security checklist before going live

- [ ] Set **`EXECUTE_AUTH_TOKEN`** + serve over **TLS** before exposing — an open `/execute` is a free code-execution + LLM-spend endpoint for the whole internet.
- [ ] Use a **dedicated, spend-capped, rate-limited** DeepSeek key (students trigger LLM calls).
- [ ] Container CPU/memory limits + the `RUN_TIMEOUT_S` cap (arbitrary code runs here).
- [ ] **Restrict egress**: ideally the only outbound host allowed is this service's own proxy →
      DeepSeek. Without that, student code could call the open internet (it still can't get the
      key, but lock egress down for defense-in-depth).
- [ ] Keep it OFF the Judge0 box (separate service, separate blast radius).

## Status / integration TODO

- [x] Runner service + key proxy + structural/observe grading.
- [ ] Deploy + provision the capped key (infra — owner).
- [ ] Edge function: route `agent` exercises to this `/execute` (instead of Judge0).
- [ ] Course generator that writes REAL LangChain exercises (run-and-observe / structural checks).
- [ ] App: render run-and-observe results (agent output / trace) like chart exercises.
</content>
