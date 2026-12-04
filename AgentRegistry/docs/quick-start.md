# A2X Registry Quick Start

> Goal: start the A2X Registry locally and complete a "register → query → deregister" loop; then learn how to configure an LLM to enable A2X semantic search.
>
> 中文: [quick-start_zh.md](quick-start_zh.md)

## 1. Prerequisites

| Dependency | Requirement |
| --- | --- |
| OS | Linux / macOS / Windows |
| Python | ≥ 3.10 |
| Port | `8000` free |
| LLM configuration | Only needed for A2X search, Traditional search, and capability-catalog construction; basic operations such as register / query / deregister do not need it |

## 2. Install

```bash
cd AgentRegistry
pip install -e '.[full]'
```

- `.[full]` installs all optional dependencies; for basic registry management, `pip install -e .` is enough (Agent Team lite mode).
- The installation registers CLI entry points including `a2x-registry`, `a2x-build`, and `a2x-register`.

## 3. Start the registry

```bash
a2x-registry
```

Listens on `http://127.0.0.1:8000` by default:

- Swagger docs: `http://127.0.0.1:8000/docs`
- Data root defaults to `~/.a2x_registry/` (database, `llm_apikey.json`, and so on live there; override with `A2X_REGISTRY_HOME`)

The Uvicorn / FastAPI startup log means the service is ready.

## 4. Register the first service

```bash
curl -X POST http://localhost:8000/api/datasets/my_dataset/services/generic \
     -H "Content-Type: application/json" \
     -d '{"name": "Flight booking", "description": "Domestic and international flight booking and query", "service_id": "flight_booking"}'
```

Expected response (a missing `dataset` is auto-created with defaults; registering the same `service_id` again acts as an update with `status` `updated`):

```json
{
  "service_id": "flight_booking",
  "dataset": "my_dataset",
  "status": "registered"
}
```

A2A agents can be registered at `/api/datasets/{dataset}/services/a2a` either by `agent_card_url` (the registry fetches the Agent Card) or with an inline `agent_card`; the response shape is the same.

## 5. Query and deregister

```bash
# List all services in the dataset (page/size pagination supported)
curl http://localhost:8000/api/datasets/my_dataset/services

# Fetch a single service by service_id
curl http://localhost:8000/api/datasets/my_dataset/services/flight_booking

# Deregister
curl -X DELETE http://localhost:8000/api/datasets/my_dataset/services/flight_booking
```

Expected deregister response:

```json
{
  "service_id": "flight_booking",
  "status": "deregistered"
}
```

## 6. (Optional) Enable A2X semantic search

1. Create the LLM configuration file `~/.a2x_registry/llm_apikey.json` (on Windows: `C:\Users\<you>\.a2x_registry\llm_apikey.json`), following the template `AgentRegistry/a2x_registry/llm_apikey.example.json`. Multiple providers are polled round-robin; any OpenAI-compatible API works:

```json
{
  "providers": [
    {
      "name": "deepseek",
      "base_url": "https://api.deepseek.com/chat/completions",
      "model": "deepseek-chat",
      "api_keys": ["sk-your-deepseek-api-key"]
    }
  ]
}
```

2. Build the capability catalog for the dataset (a background task; poll `GET /api/datasets/my_dataset/build/status`, stream logs via `GET /api/datasets/my_dataset/build/stream` over SSE):

```bash
curl -X POST http://localhost:8000/api/datasets/my_dataset/build
```

3. Search with natural language:

```bash
curl -X POST http://localhost:8000/api/search \
     -H "Content-Type: application/json" \
     -d '{"query": "help me book a flight", "method": "a2x_get_all", "dataset": "my_dataset"}'
```

`method` can be `a2x_get_all` / `a2x_get_one` / `a2x_get_important` / `vector` / `traditional`; `vector` requires the vector-search extras, and `traditional` is the MCP full-context baseline. Streaming search over WebSocket is available at `/api/search/ws`.

## 7. (Optional) Web UI

```bash
python ui/launcher.py
```

- With a built frontend (`ui/frontend/dist/` present) it is served by the backend at `http://localhost:8000`; otherwise a Vite dev server starts (`http://localhost:5173`, requires Node.js ≥ 18).
- Supports a search mode (A2X / vector / MCP comparison with visual catalog navigation) and an admin mode (dataset management, registration, catalog construction).

## 8. Stop and clean up

- Stop the registry with `Ctrl+C`.
- Data lives under the data root (default `~/.a2x_registry/`); delete that directory to wipe local data.

## Troubleshooting

| Symptom | Cause / fix |
| --- | --- |
| Search returns 503 or reports missing LLM configuration | A2X search and catalog construction need `llm_apikey.json` — see section 6 |
| `method=vector` returns 503 | Vector-search dependencies missing; reinstall with `pip install -e '.[full]'` or follow the hint |
| Port already in use | Switch with `a2x-registry --port 8080`; set the listen address with `A2X_REGISTRY_BIND` (`0.0.0.0` is rejected — bind to a concrete interface) |
| `~` path wrong on Windows | The config and data directory is `C:\Users\<you>\.a2x_registry\` |

## Next steps

- Full backend API reference: [backend_api.md](backend_api.md)
- Environment variable table: [environment.md](environment.md)
- Python client SDK: [AgentRegistry/client/README.md](../client/README.md)
- Agent Team deployment: [README_forAgentTeam.md](../README_forAgentTeam.md)
- Component selection: [Choose a component](../../docs/en/how-to/choose-a-component.md)

---

## Navigation

- [Documentation home](../../docs/README_EN.md)
- [Component matrix](../../docs/en/reference/component-matrix.md)
- [Architecture](../../docs/en/explanation/architecture.md)
