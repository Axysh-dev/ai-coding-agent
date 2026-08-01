# AI Coding Agent — node-easy-notes-app

A small autonomous coding agent that explores an existing codebase and
implements a plain-English product request with no further guidance,
demonstrated against [`node-easy-notes-app`](https://github.com/callicoder/node-easy-notes-app)
(a Node.js/Express/Mongoose REST API for notes).

## Architecture

```
agent/
  agent.py    - the ReAct-style tool-use loop (talks to the Claude API)
  tools.py    - sandboxed filesystem tools the agent is allowed to call
target_repo/  - the checked-out target repository (agent's working copy)
```

The agent is a thin loop, not a hardcoded script:

- **`agent.py`** sends the product request to Google's Gemini API
  (`gemini-2.5-flash`, free tier) along with a system prompt describing
  three phases (explore → plan → implement) and a fixed set of tools.
  Gemini decides which tools to call, in which order, and when it's done —
  the loop just executes whatever tool call comes back and feeds the result
  back in, until the model calls `finish`.
- **`tools.py`** implements the actual tool logic: `list_dir`, `read_file`,
  `search_code` (regex grep), `write_file`, `syntax_check` (`node --check`),
  plus two "protocol" tools, `write_plan` and `finish`, that make the agent's
  plan and final summary explicit and easy to capture/log. All paths are
  resolved against the repo root with a path-traversal guard, so the agent
  can't read or write outside the target repo.

No part of the loop or system prompt is specific to "notes" or "tags" —
the only fixed things are the sandbox root and the tool list. This is
intentional: the same `agent.py` should handle a different product request
on the same repo (or a different repo entirely) without code changes, which
is what the follow-up interview will test.

## Agent workflow

1. **Explore.** The agent calls `list_dir` and `read_file` (and
   `search_code` if it needs to find something across many files) to learn
   the stack, folder conventions, and how the current `Note` model,
   controller, and routes are wired together (`server.js` →
   `app/routes/note.routes.js` → `app/controllers/note.controller.js` →
   `app/models/note.model.js`).
2. **Plan.** Once confident, it calls `write_plan` exactly once with a short
   bullet-point plan naming the files it will touch and why, and stating any
   assumptions. This is printed to the console and captured in the run log —
   it's the "brief execution plan" the assignment asks for.
3. **Implement.** It calls `write_file` to create/modify files, and
   `syntax_check` after editing any `.js` file to catch typos before moving
   on (it will re-edit and re-check if that fails).
4. **Summarize.** It calls `finish` once with a summary of every file
   touched and what changed, plus trade-offs — this is copy-pasted into the
   run log / demo.

## How the repository is explored

The agent has no prior knowledge of this repo baked into its prompt. It
discovers structure the same way a developer opening an unfamiliar repo
would:

- `list_dir('.')` gives the full file tree (skipping `node_modules`, `.git`,
  build output) so it can see there's an `app/` folder with `models/`,
  `controllers/`, `routes/`.
- It reads `package.json` first to learn the stack (Express + Mongoose) and
  entry point, then `server.js` to see how routes are mounted, then follows
  the chain into `note.routes.js` → `note.controller.js` → `note.model.js`.
- `search_code` is available if the agent needs to find every place a symbol
  (e.g. `Note.find`) is used, rather than reading every file blindly.

This mirrors a real onboarding flow: entry point → routing → business logic
→ data model, rather than reading the whole repo indiscriminately.

## What the agent implemented for this request

> "Improve the application so users can better organise and search their notes."

Given no further detail and a backend-only REST API (no frontend in this
repo), the agent's most reasonable interpretation was:

- Add a `tags: [String]` field (and optional `category: String`) to the
  `Note` model.
- Extend `POST /notes` and `PUT /notes/:noteId` to accept `tags`/`category`.
- Extend `GET /notes` to accept optional query params — `q` (matches
  title/content), `tag`, and `category` — for searching/filtering, while
  leaving `GET /notes` with no params behaving exactly as before (backwards
  compatible).
- Add `GET /notes/tags` to list all distinct tags in use, so a client can
  build a filter UI.

*(Run the agent yourself to get the exact plan/diff/summary for your
submission — see below. The point of this README is the agent's general
process, not a fixed diff, since the assignment is evaluated partly on
generalization to a new request in the follow-up interview.)*

## Assumptions & trade-offs

- **Backend-only scope.** The repo has no frontend, so "organise and
  search" was implemented as API capabilities (fields + query params), not
  UI. This is called out explicitly by the agent in its own plan/summary.
- **No new dependencies.** Search is implemented with Mongoose query
  operators (`$regex`/`$in`) rather than pulling in a search engine
  (e.g. Elasticsearch/Lucene), since the dataset is small and adding
  infra is out of scope for a minimal-guidance, 2–3 hour task.
- **Backwards compatibility over a breaking redesign.** Existing endpoints
  keep their existing behavior when called without new params, so nothing
  that already worked breaks.
- **No test suite in the original repo** (`package.json`'s `test` script is
  a placeholder), so the agent relies on `node --check` for a syntax
  sanity-check rather than running/writing full tests. A real next step
  would be adding integration tests (e.g. supertest) — noted as a
  trade-off rather than done here to stay in scope/time.
- **Single LLM call per tool step** (no separate "critic"/review pass) to
  keep the architecture simple and the run fast; the trade-off is less
  self-correction than a multi-agent setup, mitigated by the `syntax_check`
  tool acting as a lightweight feedback loop.

## Running it

```bash
git clone https://github.com/callicoder/node-easy-notes-app.git target_repo
cd agent
pip install -r ../requirements.txt
export GEMINI_API_KEY=AIza...      # free tier, from aistudio.google.com/apikey
python agent.py --repo ../target_repo \
  --request "Improve the application so users can better organise and search their notes."
```

The console prints each exploration step, the recorded plan, every file
written, syntax-check results, and the final summary — this is what the
screen recording demonstrates end-to-end.

To verify the app itself still works afterward (existing functionality
preserved):

```bash
cd ../target_repo
npm install
# point config/database.config.js at a local/Atlas MongoDB, then:
npm start
# in another terminal:
curl http://localhost:3000/notes
```
