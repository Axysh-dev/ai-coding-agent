"""
agent.py
--------
A small autonomous coding agent, powered by Google's Gemini API (free tier).
Given a path to a repo and a plain-English product request, it:

  1. EXPLORES the repo using read-only tools (list_dir, read_file, search_code)
  2. Records a short PLAN (via the write_plan tool) before touching any code
  3. IMPLEMENTS the plan using write_file (and syntax_check to sanity-check
     the JS files it edits)
  4. Calls `finish` with a summary of everything it changed

The agent is deliberately generic (no notes-app-specific logic is hardcoded
into the loop or the system prompt) so it generalises to new requests on the
same repo -- only the tools and the sandbox root are fixed.

Usage:
    export GEMINI_API_KEY=AIza...
    python agent.py --repo ../target_repo --request "Improve the application
        so users can better organise and search their notes."
"""

from __future__ import annotations
import argparse
import os
import sys
import time

from google import genai
from google.genai import types
from google.genai import errors as genai_errors

from tools import RepoSandbox

MODEL_CANDIDATES = ["gemini-flash-latest", "gemini-3-flash", "gemini-2.5-flash"]
MAX_TURNS = 30

SYSTEM_PROMPT = """You are an autonomous coding agent. You are given a path to an \
existing code repository (already checked out on disk) and a single product \
request written by a non-technical stakeholder. You do not get any other \
requirements or clarification.

Work in three phases, in order:

1. EXPLORE. Use list_dir, read_file and search_code to understand the \
   project: its stack, structure, existing conventions, and how the \
   relevant feature area is currently implemented. Read enough to be \
   confident, but don't read every file if it's not relevant.

2. PLAN. Once you understand the codebase, call write_plan exactly once \
   with a short (5-10 bullet) concrete plan: what you will change, in \
   which files, and why. Pick a reasonable, minimal-but-real interpretation \
   of the request -- state any assumptions in the plan itself.

3. IMPLEMENT. Use write_file to make the changes. Preserve all existing \
   functionality (don't remove or break existing endpoints/behavior unless \
   the request requires it). After editing a .js file, call syntax_check on \
   it. If it reports a syntax error, fix the file and re-check before moving \
   on. Keep changes consistent with the existing code style in the repo.

When you are done, call finish exactly once with a clear summary of every \
file you created or modified and what changed in each, plus any \
assumptions or trade-offs you made. Do not call any tool after finish.

Be efficient: prefer a small number of well-chosen tool calls over reading \
the entire repository file by file."""

# ---- tool schemas (Gemini's function-calling format) -------------------

def _schema(properties: dict, required: list[str]) -> types.Schema:
    return types.Schema(
        type=types.Type.OBJECT,
        properties={k: types.Schema(type=types.Type.STRING, description=v) for k, v in properties.items()},
        required=required,
    )

TOOL_DECLARATIONS = [
    types.FunctionDeclaration(
        name="list_dir",
        description="Recursively list all files under a directory in the repo (skips node_modules/.git). Use '.' for repo root.",
        parameters=_schema({"rel_path": "Path relative to repo root, e.g. '.' or 'app/models'"}, ["rel_path"]),
    ),
    types.FunctionDeclaration(
        name="read_file",
        description="Read the full text contents of a file in the repo.",
        parameters=_schema({"rel_path": "Path to the file, relative to repo root"}, ["rel_path"]),
    ),
    types.FunctionDeclaration(
        name="search_code",
        description="Regex search across all files under a path. Returns matching lines as file:line:text.",
        parameters=_schema({"pattern": "Python regex to search for", "rel_path": "Path to search under, default '.'"}, ["pattern"]),
    ),
    types.FunctionDeclaration(
        name="write_file",
        description="Create a new file or overwrite an existing file in the repo with the given content.",
        parameters=_schema({"rel_path": "Path to write, relative to repo root", "content": "Full file content"}, ["rel_path", "content"]),
    ),
    types.FunctionDeclaration(
        name="syntax_check",
        description="Run `node --check` on a .js file to catch syntax errors after editing it.",
        parameters=_schema({"rel_path": "Path to the .js file"}, ["rel_path"]),
    ),
    types.FunctionDeclaration(
        name="write_plan",
        description="Record your execution plan before implementing. Call this exactly once, after exploring and before writing any code.",
        parameters=_schema({"plan": "Markdown bullet list: files to change, what changes, and any assumptions."}, ["plan"]),
    ),
    types.FunctionDeclaration(
        name="finish",
        description="Call this exactly once when all changes are complete, with a summary of what was done.",
        parameters=_schema({"summary": "Markdown summary of every file changed/created and what changed, plus assumptions/trade-offs."}, ["summary"]),
    ),
]

GEMINI_TOOLS = [types.Tool(function_declarations=TOOL_DECLARATIONS)]


def _generate_with_retry(client: "genai.Client", **kwargs):
    """The free tier allows only a few requests per minute. On a 429, wait
    for the delay Google tells us (or a sane default) and retry, instead of
    crashing the whole run."""
    max_attempts = 6
    for attempt in range(1, max_attempts + 1):
        try:
            return client.models.generate_content(**kwargs)
        except genai_errors.ClientError as e:
            if getattr(e, "code", None) != 429 or attempt == max_attempts:
                raise
            wait_s = 20
            try:
                # Google's error body usually includes a suggested retryDelay
                for d in e.details.get("error", {}).get("details", []):
                    if "retryDelay" in d:
                        wait_s = int(float(str(d["retryDelay"]).rstrip("s"))) + 2
            except Exception:  # noqa: BLE001
                pass
            print(f"  [rate limited, waiting {wait_s}s before retry {attempt}/{max_attempts}]")
            time.sleep(wait_s)


def _resolve_model(client: "genai.Client") -> str:
    """Google renames/retires free-tier model IDs every few months. Try each
    candidate with a trivial call and use the first one that works, instead
    of hardcoding a single name that may 404 for new users."""
    last_error = None
    for name in MODEL_CANDIDATES:
        try:
            _generate_with_retry(client, model=name, contents="ping")
            return name
        except Exception as e:  # noqa: BLE001
            last_error = e
            continue
    raise RuntimeError(
        f"None of the candidate models {MODEL_CANDIDATES} worked. "
        f"Check https://aistudio.google.com for current free-tier model names "
        f"and add the exact ID to MODEL_CANDIDATES in agent.py. Last error: {last_error}"
    )


def run_agent(repo_path: str, request: str, verbose: bool = True) -> dict:
    sandbox = RepoSandbox(repo_path)
    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    model = _resolve_model(client)
    if verbose:
        print(f"[using model: {model}]")

    config = types.GenerateContentConfig(
        system_instruction=SYSTEM_PROMPT,
        tools=GEMINI_TOOLS,
    )

    contents = [
        types.Content(
            role="user",
            parts=[types.Part(text=f"Repo root: {sandbox.root}\n\nProduct request:\n{request}")],
        )
    ]

    plan_text = None
    finish_summary = None
    turn = 0

    for turn in range(1, MAX_TURNS + 1):
        if turn > 1:
            time.sleep(13)  # free tier: 5 requests/minute -> stay under that pace
        response = _generate_with_retry(client, model=model, contents=contents, config=config)
        candidate = response.candidates[0]
        contents.append(candidate.content)

        function_calls = [p.function_call for p in candidate.content.parts if p.function_call]

        # Echo any reasoning/text the model produced this turn
        if verbose:
            for p in candidate.content.parts:
                if p.text and p.text.strip():
                    print(f"\n[turn {turn}] {p.text.strip()}\n")

        if not function_calls:
            break  # model stopped without calling finish

        response_parts = []
        for fc in function_calls:
            name, inp = fc.name, dict(fc.args)
            if verbose:
                shown = {k: (v[:120] + "..." if isinstance(v, str) and len(v) > 120 else v) for k, v in inp.items()}
                print(f"  -> {name}({shown})")

            try:
                if name == "list_dir":
                    result = sandbox.list_dir(inp["rel_path"])
                elif name == "read_file":
                    result = sandbox.read_file(inp["rel_path"])
                elif name == "search_code":
                    result = sandbox.search_code(inp["pattern"], inp.get("rel_path", "."))
                elif name == "write_file":
                    result = sandbox.write_file(inp["rel_path"], inp["content"])
                elif name == "syntax_check":
                    result = sandbox.syntax_check(inp["rel_path"])
                elif name == "write_plan":
                    plan_text = inp["plan"]
                    result = "Plan recorded."
                    if verbose:
                        print(f"\n=== EXECUTION PLAN ===\n{plan_text}\n=======================\n")
                elif name == "finish":
                    finish_summary = inp["summary"]
                    result = "Done."
                else:
                    result = f"ERROR: unknown tool {name}"
            except Exception as e:
                result = f"ERROR: {e}"

            response_parts.append(types.Part.from_function_response(name=name, response={"result": result}))

        contents.append(types.Content(role="user", parts=response_parts))

        if finish_summary is not None:
            break

    return {"plan": plan_text, "summary": finish_summary, "turns": turn}


def main():
    parser = argparse.ArgumentParser(description="Autonomous coding agent for a target repo.")
    parser.add_argument("--repo", required=True, help="Path to the target repository")
    parser.add_argument("--request", required=True, help="Plain-English product request")
    args = parser.parse_args()

    if not os.environ.get("GEMINI_API_KEY"):
        print("ERROR: set GEMINI_API_KEY in your environment.", file=sys.stderr)
        sys.exit(1)

    result = run_agent(args.repo, args.request)

    print("\n" + "=" * 60)
    print("FINAL SUMMARY")
    print("=" * 60)
    print(result["summary"] or "(agent did not call finish)")


if __name__ == "__main__":
    main()
