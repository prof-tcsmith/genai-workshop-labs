# Live demos — the building blocks of GenAI

Companion live demos to the *Enterprise AI for IS Faculty* deck, also used in class. One
Streamlit app that assembles a GenAI system one piece at a time: **seven labs**, each one
breaking the one before it, and two more to take further. Pick a **provider (OpenAI or
Anthropic/Claude)** in the sidebar; a shared key may already be set, or paste your own.

| Lab | Page | Shows |
|---|---|---|
| **1 · A model becomes an app** | Chatbot | system prompt + one message; no memory, no guardrails |
| **2 · It forgets your last sentence** | Memory | session history replayed each turn — see what the model "remembers" |
| **3 · It will answer anything** | Guardrails | a narrow support bot with a fail-closed scope check you can watch fire |
| **4 · Ground it in your documents** | Grounding & RAG | model-alone vs. grounded + cited over a small corpus |
| **5 · Then break it** | Build & break a RAG | sabotage chunking / staleness / permissions and watch quality collapse |
| **6 · It knows, but can't act** | Tools & the agent loop | a real plan→call→observe loop with a human approval gate on writes |
| **7 · Agents over MCP + A2A** | Multi-agent & governance | specialist agents collaborate under RBAC, an approval gate, and an audit log |
| Going further · **8** | Red team | run injection / exfiltration / unauthorized-write attacks, then enable controls |
| Going further · **9** | Evaluate & validate | a golden-set eval, an LLM judge, a must-refuse case, and a go / no-go |

The sidebar is the only navigation (Streamlit's automatic page list is off in
`.streamlit/config.toml`): a page that is not in `shared/core.py`'s `ROUTE_NAV` or `MORE_NAV`
cannot be reached.

## Provider: OpenAI or Claude
Chat runs on either vendor — choose it in the sidebar, or set `LLM_PROVIDER`
(`openai` | `anthropic`) in `.env`/Secrets. **Embeddings always use OpenAI**
(Anthropic has no embeddings API), so the RAG demos need `OPENAI_API_KEY` set even
when chat runs on Claude — itself a useful "avoid lock-in" lesson.

## Run it (Docker — one command)
```bash
cd live-demos
docker compose up --build
# open http://localhost:8501, pick a provider, and paste the key in the sidebar
```

Stop with `Ctrl-C`; `docker compose down` to remove the container.

## Run it (without Docker)
```bash
cd live-demos
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
streamlit run app.py
```

## Check it offline (no key)
```bash
cd live-demos
uv run --python 3.12 --with-requirements requirements.txt tests/run_flows.py
```
Loads every page and presses every lab's buttons against a local stand-in for the model service
(`tests/stub_provider.py`), on a copy of the app with no secrets in it. It shows the code paths run on
the pinned libraries; it cannot show what a real model answers, so walk the labs once with a real key
before a session. `tests/` is not published by `sync-public.sh`.

## Notes
- The key stays in the browser session only; demos use a cheap model
  (`gpt-4o-mini` or `claude-haiku-4-5`) with capped output and a per-session request limit.
- Retrieval (Labs 4 and 5) uses an in-memory index over OpenAI embeddings, or a Pinecone index when a
  `pinecone_api_key` is set. Lab 6's order system is in memory, or Neon Postgres when a `database_url` is set.
- **Library versions are pinned** in `requirements.txt` here and in the repo-root `requirements.txt`.
  Streamlit Community Cloud installs from the file beside the entrypoint (this one) when there is one,
  otherwise from the repo root. Keep the two in step, and raise a pin only after running the labs on
  the new version: an unpinned rebuild broke Lab 7 when `mcp` 2.x was released.
- See `../live-demos-guide.md` for facilitation notes (what to point out at each lab)
  and `../DEPLOY.md` for the broader hosting picture.
