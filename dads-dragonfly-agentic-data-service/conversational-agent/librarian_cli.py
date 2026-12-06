# Copyright 2026 DragonflyDB, Ltd.
# SPDX-License-Identifier: Apache-2.0
"""
Librarian operations from the command line -- every /librarian/* route plus
the write-confirmation gate, with no browser involved. Covers: dataset
descriptions, curated SQL samples, the knowledge base (rules/facts), the
decision ledger, background scheduler jobs, session admin, the shared-memory
pool, the usage report (whole, or just its storage-by-user section) and the
reports saved each time one is generated, and confirming a gated
redis_command/sql write.

All /librarian/* routes are HTTP Basic Auth (a librarian account's actual
password, same as the web UI) -- not the Bearer API key conversational-agent's
other doors use. See how-to-be-a-data-librarian.md for the full tour with
examples; this is the reference for exact flags.

Examples:
    python librarian_cli.py datasets list
    python librarian_cli.py samples confirm "how many X in Y" "SELECT ..."
    python librarian_cli.py knowledge add --kind rule --domain tone \\
        --title "Always cite units" --text "State currency amounts with a symbol."
    python librarian_cli.py decisions list
    python librarian_cli.py confirm-write --session s1 --api-key AbC... \\
        redis SET foo bar
"""

from __future__ import annotations

import argparse
import json
import sys
from urllib.parse import quote

import requests

DEFAULT_BASE_URL = "http://localhost:8080"
DEFAULT_LIBRARIAN_USER = "datalibrarian"
DEFAULT_LIBRARIAN_PASSWORD = "dlpass26"  # the seeded default -- see --help's own warning


def _print(obj) -> None:
    print(json.dumps(obj, indent=2, default=str))


def _request(method: str, base_url: str, path: str, auth=None, headers=None, json_body=None, timeout=30):
    r = requests.request(method, f"{base_url}{path}", auth=auth, headers=headers, json=json_body, timeout=timeout)
    try:
        body = r.json()
    except ValueError:
        body = {"status_code": r.status_code, "text": r.text[:2000]}
    if not r.ok and isinstance(body, dict) and "error" not in body:
        body = {"status_code": r.status_code, **body}
    return body


def _basic(args) -> tuple[str, str]:
    return (args.librarian_user, args.librarian_password)


# ── datasets ───────────────────────────────────────────────────────────────

def datasets_list(args):
    _print(_request("GET", args.base_url, "/librarian/datasets", auth=_basic(args)))


def datasets_describe(args):
    _print(_request("POST", args.base_url, f"/librarian/datasets/{args.name}",
                     auth=_basic(args), json_body={"description": args.description}))


# ── curated SQL samples (tool-trust / decision-ledger fast-track) ──────────

def samples_list(args):
    _print(_request("GET", args.base_url, "/librarian/sample_queries", auth=_basic(args)))


def samples_preview(args):
    _print(_request("POST", args.base_url, "/librarian/sample_queries/preview",
                     auth=_basic(args), json_body={"sql": args.sql}))


def samples_confirm(args):
    _print(_request("POST", args.base_url, "/librarian/sample_queries/confirm",
                     auth=_basic(args), json_body={"prompt": args.prompt, "sql": args.sql}))


def samples_delete(args):
    _print(_request("POST", args.base_url, f"/librarian/sample_queries/{args.entry_id}/delete",
                     auth=_basic(args)))


# ── knowledge base (rules + facts) ──────────────────────────────────────────

def knowledge_list(args):
    _print(_request("GET", args.base_url, "/librarian/knowledge", auth=_basic(args)))


def knowledge_add(args):
    _print(_request("POST", args.base_url, "/librarian/knowledge/add", auth=_basic(args), json_body={
        "title": args.title, "text": args.text, "domain": args.domain or "", "kind": args.kind,
    }))


def knowledge_delete(args):
    _print(_request("POST", args.base_url, f"/librarian/knowledge/{args.entry_id}/delete",
                     auth=_basic(args)))


# ── decision ledger ──────────────────────────────────────────────────────────

def decisions_list(args):
    _print(_request("GET", args.base_url, "/librarian/decisions", auth=_basic(args)))


def decisions_reset(args):
    _print(_request("POST", args.base_url, f"/librarian/decisions/{args.shape_key}/reset",
                     auth=_basic(args)))


# ── background scheduler jobs ───────────────────────────────────────────────

def jobs_list(args):
    _print(_request("GET", args.base_url, "/librarian/scheduler/jobs", auth=_basic(args)))


def jobs_cancel(args):
    _print(_request("POST", args.base_url, f"/librarian/scheduler/jobs/{args.job_id}/cancel",
                     auth=_basic(args)))


# ── usage report ─────────────────────────────────────────────────────────────

def report(args):
    path = f"/librarian/report?days={args.days}" + ("&ai=1" if args.ai else "")
    _print(_request("GET", args.base_url, path, auth=_basic(args), timeout=args.timeout))


def storage(args):
    """The usage report's storage section alone. It is a snapshot, not a
    window, so the shortest window keeps the rest of the report cheap, and
    save=0 keeps this one-section look out of the saved reports."""
    report = _request("GET", args.base_url, "/librarian/report?days=1&save=0", auth=_basic(args))
    _print(report.get("storage", report))


def reports_list(args):
    _print(_request("GET", args.base_url, f"/librarian/reports?limit={args.limit}", auth=_basic(args)))


def reports_get(args):
    _print(_request("GET", args.base_url, f"/librarian/reports/{quote(args.report_id, safe='')}", auth=_basic(args)))


# ── session admin ────────────────────────────────────────────────────────────

def sessions_users(args):
    _print(_request("GET", args.base_url, "/librarian/sessions/users", auth=_basic(args)))


def sessions_trim(args):
    _print(_request("POST", args.base_url, "/librarian/sessions/trim", auth=_basic(args), json_body={
        "user_id": args.user or "", "mode": args.mode, "value": args.value,
    }))


# ── shared-memory pool ───────────────────────────────────────────────────────

def shared_list(args):
    _print(_request("GET", args.base_url, "/librarian/shared", auth=_basic(args)))


def shared_update(args):
    _print(_request("POST", args.base_url, f"/librarian/shared/{args.entry_id}",
                     auth=_basic(args), json_body={"response": args.response}))


def shared_unshare(args):
    _print(_request("POST", args.base_url, f"/librarian/shared/{args.entry_id}/unshare",
                     auth=_basic(args)))


# ── write confirmation gate (Bearer API key, not Basic auth) ────────────────

def mint_key(args):
    """A librarian account's own API key, needed for confirm-write below --
    Basic Auth (the password) mints it, the same password-not-key-gated
    convention every account's key minting uses."""
    _print(_request("POST", args.base_url, f"/u/{args.librarian_user}/api/key", auth=_basic(args)))


def confirm_write(args):
    """Approve exactly one pending write a chat turn was blocked on -- the
    only path that ever actually runs a redis_command write or a sql_query
    INSERT/UPDATE (agent.py's redis_command_confirmation_message /
    sql_query_confirmation_message). Requires a librarian account's API key
    (see mint-key), not the Basic Auth the other subcommands use."""
    headers = {"Authorization": f"Bearer {args.api_key}"}
    if args.kind == "redis":
        body = {"tool": "redis_command", "command": args.command, "args": args.args or None}
    else:
        body = {"tool": "sql_query", "args": {"sql": args.sql}}
    _print(_request(
        "POST", args.base_url, f"/u/{args.user}/api/chat/{args.session}/confirm_command",
        headers=headers, json_body=body,
    ))


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("--base-url", default=DEFAULT_BASE_URL)
    ap.add_argument("--librarian-user", default=DEFAULT_LIBRARIAN_USER)
    ap.add_argument(
        "--librarian-password", default=DEFAULT_LIBRARIAN_PASSWORD,
        help=f"default is the seeded placeholder ({DEFAULT_LIBRARIAN_PASSWORD}) -- rotate it in a real "
             "deployment (agent.py's set_password, not the env var -- see care-and-feeding.md §2) and "
             "pass the real one here",
    )
    sub = ap.add_subparsers(dest="resource", required=True)

    p = sub.add_parser("datasets", help="dataset descriptions")
    rsub = p.add_subparsers(dest="action", required=True)
    rsub.add_parser("list").set_defaults(func=datasets_list)
    a = rsub.add_parser("describe")
    a.add_argument("name")
    a.add_argument("description")
    a.set_defaults(func=datasets_describe)

    p = sub.add_parser("samples", help="curated SQL samples (fast-tracks the decision ledger)")
    rsub = p.add_subparsers(dest="action", required=True)
    rsub.add_parser("list").set_defaults(func=samples_list)
    a = rsub.add_parser("preview", help="run SQL for real, no logging -- see the result before confirming")
    a.add_argument("sql")
    a.set_defaults(func=samples_preview)
    a = rsub.add_parser("confirm", help="re-run SQL for real; on success, curate it as a trusted example")
    a.add_argument("prompt", help="the natural-language question this query answers (matched by meaning later)")
    a.add_argument("sql")
    a.set_defaults(func=samples_confirm)
    a = rsub.add_parser("delete")
    a.add_argument("entry_id")
    a.set_defaults(func=samples_delete)

    p = sub.add_parser("knowledge", help="the grounding knowledge base (rules + facts)")
    rsub = p.add_subparsers(dest="action", required=True)
    rsub.add_parser("list").set_defaults(func=knowledge_list)
    a = rsub.add_parser("add")
    a.add_argument("--kind", choices=("rule", "fact"), required=True)
    a.add_argument("--title", required=True)
    a.add_argument("--text", required=True)
    a.add_argument("--domain", default="")
    a.set_defaults(func=knowledge_add)
    a = rsub.add_parser("delete")
    a.add_argument("entry_id")
    a.set_defaults(func=knowledge_delete)

    p = sub.add_parser("decisions", help="the (tool, shape) trust ledger")
    rsub = p.add_subparsers(dest="action", required=True)
    rsub.add_parser("list").set_defaults(func=decisions_list)
    a = rsub.add_parser("reset", help="forget one entry -- it re-earns trust from new evidence, isn't suppressed")
    a.add_argument("shape_key")
    a.set_defaults(func=decisions_reset)

    p = sub.add_parser("jobs", help="background scheduler jobs")
    rsub = p.add_subparsers(dest="action", required=True)
    rsub.add_parser("list").set_defaults(func=jobs_list)
    a = rsub.add_parser("cancel")
    a.add_argument("job_id")
    a.set_defaults(func=jobs_cancel)

    a = sub.add_parser("report", help="the full usage report (what the librarian page's Usage Report card shows)")
    a.add_argument("--days", type=int, default=7, help="window in days; the server clamps it to 1-365, how long audit data is kept (default 7)")
    a.add_argument("--ai", action="store_true", help="add the LLM recommendations pass (slower)")
    a.add_argument("--timeout", type=int, default=360,
                   help="seconds to wait; the AI pass alone may take up to 300 (default 360)")
    a.set_defaults(func=report)

    sub.add_parser("storage", help="the 3 users holding the most data, by category and Dragonfly type"
                   ).set_defaults(func=storage)

    p = sub.add_parser("reports", help="usage reports saved each time one is generated")
    rsub = p.add_subparsers(dest="action", required=True)
    a = rsub.add_parser("list", help="newest first, without their bodies")
    a.add_argument("--limit", type=int, default=50)
    a.set_defaults(func=reports_list)
    a = rsub.add_parser("get", help="one saved report in full")
    a.add_argument("report_id", help="its id, the UTC creation time, e.g. 2026-12-03T15:50:06.123Z")
    a.set_defaults(func=reports_get)

    p = sub.add_parser("sessions", help="session administration across accounts")
    rsub = p.add_subparsers(dest="action", required=True)
    rsub.add_parser("users").set_defaults(func=sessions_users)
    a = rsub.add_parser("trim")
    a.add_argument("--user", default="", help="omit to trim every account")
    a.add_argument("--mode", choices=("volume", "date"), default="volume")
    a.add_argument("--value", type=int, required=True, help="keep N most recent (volume) or N days (date)")
    a.set_defaults(func=sessions_trim)

    p = sub.add_parser("shared", help="the shared-memory cache pool")
    rsub = p.add_subparsers(dest="action", required=True)
    rsub.add_parser("list").set_defaults(func=shared_list)
    a = rsub.add_parser("update")
    a.add_argument("entry_id")
    a.add_argument("response")
    a.set_defaults(func=shared_update)
    a = rsub.add_parser("unshare")
    a.add_argument("entry_id")
    a.set_defaults(func=shared_unshare)

    a = sub.add_parser("mint-key", help="mint this librarian account's own API key, for confirm-write")
    a.set_defaults(func=mint_key)

    a = sub.add_parser("confirm-write", help="approve one pending redis_command/sql write (needs --api-key)")
    a.add_argument("--user", default=None, help="defaults to --librarian-user")
    a.add_argument("--session", required=True, help="the session_id the blocked turn happened in")
    a.add_argument("--api-key", required=True, help="from mint-key")
    wsub = a.add_subparsers(dest="kind", required=True)
    r = wsub.add_parser("redis")
    r.add_argument("command")
    r.add_argument("args", nargs="*")
    s = wsub.add_parser("sql")
    s.add_argument("sql")
    a.set_defaults(func=confirm_write)

    return ap


def main() -> None:
    ap = build_parser()
    args = ap.parse_args()
    if getattr(args, "resource", None) == "confirm-write" and args.user is None:
        args.user = args.librarian_user
    try:
        args.func(args)
    except requests.RequestException as e:
        print(json.dumps({"error": f"request failed: {e}"}), file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
