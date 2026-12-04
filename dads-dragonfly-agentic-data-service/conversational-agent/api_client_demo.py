# Copyright 2026 DragonflyDB, Ltd.
# SPDX-License-Identifier: Apache-2.0
"""
Reusable JSON API chat client -- sends one real turn through
POST /u/<user_id>/api/chat/<session_id> and reports not just the HTTP reply
but what the choreo dispatch layer (choreo.py) actually did in Dragonfly for
that one call: whether the session is tracked in ACTIVE_SESSIONS_KEY, the
request/response stream entries this call produced, and cg_agent's pending
count on the request stream (0 after a normal reply, >0 if the handler raised
and the entry is still sitting there for a future triage pass to recover --
see choreographer-proposal.md §7.7).

Examples:
    python api_client_demo.py "how many reviews are there?"
    python api_client_demo.py --session demo-1 --tool-mode "list the search indexes"
    python api_client_demo.py --key AbCdEf123... "second turn, same key, new session"

    # Assisted mode: converse normally; the reply's lookup_question shows the
    # standalone question the agent looked up, when it decided to look one up.
    python api_client_demo.py --session demo-2 --assisted-mode "which instrument has the most reviews?"
    python api_client_demo.py --session demo-2 --assisted-mode "and how many of those are 5 stars?"

    # Resolving a "Pick a table and columns to continue" wizard reply: resend
    # the same question, same session, with the table/columns it asked for.
    python api_client_demo.py --session demo-1 --tool-mode \
        --sql-wizard-table idx_musicequipment_reviews --sql-wizard-columns asin,overall \
        "how many reviews are there?"

    # The real column names for a table, without a chat turn -- e.g. to pick
    # --sql-wizard-columns. Limited to the session's datasets once it has some.
    python api_client_demo.py --session demo-1 --list-columns idx_takearide_rides

Run from conversational-agent/ with that directory's venv active (it imports
choreo.py and settings.py as siblings, the same way app.py does).
"""

from __future__ import annotations

import argparse
import json
import time
import uuid

import redis
import requests

import choreo


def _decode(v):
    return v.decode() if isinstance(v, bytes) else v


def create_account(base_url: str, user_id: str, password: str) -> None:
    # A no-op if user_id already exists (see app.py's user_new) -- safe to call
    # on every run rather than asking the caller to track account state.
    requests.post(
        f"{base_url}/user/new",
        data={"user_id": user_id, "password": password, "role": "user"},
        allow_redirects=False, timeout=10,
    )


def mint_api_key(base_url: str, user_id: str, password: str) -> str:
    r = requests.post(f"{base_url}/u/{user_id}/api/key", auth=(user_id, password), timeout=10)
    r.raise_for_status()
    return r.json()["api_key"]


def list_columns(base_url: str, user_id: str, session_id: str, api_key: str,
                 table: str) -> requests.Response:
    return requests.get(
        f"{base_url}/u/{user_id}/api/chat/{session_id}/sql_wizard/columns",
        headers={"Authorization": f"Bearer {api_key}"},
        params={"table": table},
        timeout=30,
    )


def send_chat(base_url: str, user_id: str, session_id: str, api_key: str,
              prompt: str, tool_mode: bool, datasets: list[str] | str,
              sql_wizard: dict | None = None, assisted: bool = False) -> tuple[requests.Response, float]:
    body = {"input": prompt, "tool_mode": tool_mode, "assisted": assisted, "datasets": datasets}
    if sql_wizard:
        body["sql_wizard"] = sql_wizard
    t0 = time.monotonic()
    r = requests.post(
        f"{base_url}/u/{user_id}/api/chat/{session_id}",
        headers={"Authorization": f"Bearer {api_key}"},
        json=body,
        # A beat past choreo's own REQUEST_TIMEOUT_S/run_async ceiling (600s)
        # so a real 504 from the server is what this client reports, not its
        # own client-side read timeout racing it.
        timeout=610,
    )
    return r, time.monotonic() - t0


def show_choreo_state(redis_url: str, session_id: str) -> None:
    r = redis.Redis.from_url(redis_url, decode_responses=False)
    print("\n--- choreo state for this session ---")
    print(f"active_sessions member: {bool(r.sismember(choreo.ACTIVE_SESSIONS_KEY, session_id))}")

    for label, key in (
        ("request stream", choreo.request_stream_key(session_id)),
        ("response stream", choreo.response_stream_key(session_id)),
    ):
        entries = r.xrevrange(key, count=3)
        print(f"\n{label} ({key}), last {len(entries)} entr{'y' if len(entries) == 1 else 'ies'}:")
        for entry_id, fields in entries:
            decoded = {_decode(k): _decode(v) for k, v in fields.items()}
            print(f"  {_decode(entry_id)}: {json.dumps(decoded, indent=2, default=str)[:800]}")

    req_key = choreo.request_stream_key(session_id)
    try:
        print(f"\n{req_key} / {choreo.CG_AGENT} pending: {r.xpending(req_key, choreo.CG_AGENT)}")
    except redis.ResponseError as e:
        print(f"\n(no pending-entries summary -- group may not exist yet: {e})")


def main() -> None:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("prompt", nargs="?", help="the chat message to send (not needed with --list-columns)")
    ap.add_argument("--base-url", default="http://localhost:8080")
    ap.add_argument("--redis-url", default="redis://localhost:6379")
    ap.add_argument("--user", default="choreo-demo")
    ap.add_argument("--password", default="choreo-demo-pw")
    ap.add_argument("--session", default=None,
                     help="reuse a session_id across runs; default is a fresh one each time")
    ap.add_argument("--key", default=None,
                     help="an existing API key; mints one via --user/--password if omitted")
    ap.add_argument("--tool-mode", action="store_true")
    ap.add_argument("--assisted-mode", action="store_true",
                    help="let the agent decide each turn whether to look the answer up")
    ap.add_argument("--datasets", default="all",
                     help='comma-separated dataset names this session may use, or "all" '
                          "(default); fixed by the session's first request")
    ap.add_argument("--sql-wizard-table", default=None,
                     help="answer a prior 'Pick a table and columns to continue' reply: "
                          "the table it offered (see its wizard.tables list)")
    ap.add_argument("--sql-wizard-columns", default=None,
                     help="comma-separated column names for --sql-wizard-table -- at least "
                          "one must be a real column on that table, or the server rejects it; "
                          "fetch the real names via GET .../sql_wizard/columns?table=<table> "
                          "if unsure")
    ap.add_argument("--list-columns", metavar="TABLE", default=None,
                     help="print TABLE's column names and exit, instead of sending a chat message")
    ap.add_argument("--no-choreo-state", action="store_true",
                     help="skip the Dragonfly state dump, show only the HTTP round trip")
    args = ap.parse_args()
    if not args.prompt and not args.list_columns:
        ap.error("a prompt is required unless --list-columns is given")

    if args.sql_wizard_table and not args.sql_wizard_columns:
        ap.error("--sql-wizard-table needs --sql-wizard-columns too (comma-separated)")
    sql_wizard = None
    if args.sql_wizard_table:
        sql_wizard = {
            "table": args.sql_wizard_table,
            "columns": [c.strip() for c in args.sql_wizard_columns.split(",") if c.strip()],
        }

    session_id = args.session or f"demo-{uuid.uuid4().hex[:8]}"
    api_key = args.key
    if api_key is None:
        print(f"creating/confirming account {args.user!r} and minting an API key...")
        create_account(args.base_url, args.user, args.password)
        api_key = mint_api_key(args.base_url, args.user, args.password)
        # Printed only when freshly minted -- a --key the caller already had
        # is not new information, echoing it back teaches nothing.
        print(f"api_key: {api_key}")

    print(f"\nsession: {session_id}")
    if args.list_columns:
        r = list_columns(args.base_url, args.user, session_id, api_key, args.list_columns)
        print(f"columns of {args.list_columns!r}: HTTP {r.status_code}")
        try:
            print(json.dumps(r.json(), indent=2))
        except ValueError:
            print(r.text[:2000])
        return
    print(f"sending: {args.prompt!r} (tool_mode={args.tool_mode}, assisted={args.assisted_mode}, sql_wizard={sql_wizard})")
    datasets = "all" if args.datasets == "all" else [d.strip() for d in args.datasets.split(",") if d.strip()]
    r, elapsed = send_chat(args.base_url, args.user, session_id, api_key, args.prompt,
                           args.tool_mode, datasets, sql_wizard, assisted=args.assisted_mode)

    print(f"\nHTTP {r.status_code} in {elapsed:.1f}s")
    try:
        print(json.dumps(r.json(), indent=2))
    except ValueError:
        print(r.text[:2000])

    if not args.no_choreo_state:
        show_choreo_state(args.redis_url, session_id)


if __name__ == "__main__":
    main()
