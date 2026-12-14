# ADR 0025: MCP server + function-calling demo agent

- Status: accepted (Phase 8) · Spec: D25

## Context
SafeRun exists to be a tool for AI agents. We need to show that it works as one:
a model writes code, SafeRun runs it, the result goes back to the model. We also
want the strongest argument for isolation: a prompt injection that fools the model
and still gets nowhere.

## Options
- Integrate one agent framework (LangChain, an SDK's tool runner): ties the demo to
  a framework and hides the loop, which is what we want to teach.
- **A ~150-line agent loop of our own + an MCP server**: the loop is visible, and
  MCP makes SafeRun usable from any MCP client without writing code.

## Decision
- `saferun.client.SafeRunClient`: a small async HTTP client (retries 429 with
  `Retry-After`, polls 202s). The MCP server and the agent both use it, so they
  are ordinary API customers with an API key: **no Docker access, no code
  execution in their own process**.
- `mcp_server/` (official MCP Python SDK, `MCPServer`, stdio transport): tools
  `run_python`, `create_session`, `run_in_session`, `close_session`,
  `get_output_file`. Every tool and parameter description says where files go
  (`/workspace/out/`), because the model only sees descriptions. Images come back
  as MCP image content; output is clipped to keep the model's context small.
- `agent_demo/`: a `Provider` interface in the OpenAI chat format (Gemini, OpenAI,
  Groq, Ollama and others accept it) with one real implementation over `httpx`,
  plus a `ScriptedProvider` that replays a fixed plan. The scripted provider lets
  the demo and its tests run with no LLM key, deterministically; only the "model"
  is scripted, every run is real.
- The injection scenario plays a model that **obeys** the hidden instruction (the
  worst case). The system prompt also tells the model that file contents are data,
  but prompts are not a security boundary; the sandbox is.

## Consequences
- This machine has no LLM API key, so the real-provider path is tested with a fake
  HTTP transport (request shape, tool-call parsing, errors), not against a live
  model. docs/DEMO.md says how to run it with a key.
- The MCP server holds a SafeRun API key in its environment; it should be a key with
  low limits, made for that client. The sandbox never sees it (test:
  `test_prompt_injection_is_blocked`).
