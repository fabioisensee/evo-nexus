#!/usr/bin/env python3
"""
AdvBox query script — calls app.advbox.com.br/api/v1 directly.

Uses requests.Session() (mandatory — Cloudflare blocks bare requests).
Mirrors guardrails from controller_li/financial/advbox_api.py.
"""
import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, date
from pathlib import Path

import requests

BASE_URL = "https://app.advbox.com.br/api/v1"
DEFAULT_GET_RPM = 30  # official rate limit

AMOUNT_BR_RE = re.compile(r"^-?\d+,\d{2}$")
COMPETENCE_RE = re.compile(r"^(0[1-9]|1[0-2])/\d{4}$")

TABLE_FIELDS = {
    "customers": ["id", "name", "identification", "email", "phone"],
    "lawsuits": ["id", "process_number", "customers_id", "status", "competence"],
    "posts": ["id", "lawsuits_id", "task", "date_deadline", "created_at"],
    "publications": ["id", "lawsuits_id", "content", "publication_date"],
    "transactions": ["id", "entry_type", "amount", "date_due", "date_payment", "description"],
    "last_movements": ["id", "lawsuits_id", "description", "date", "created_at"],
}


def _load_dotenv():
    """Load .env from the evonexus project root (skill is at .claude/skills/int-advbox/scripts/)."""
    env_path = Path(__file__).resolve().parents[4] / ".env"
    if not env_path.exists():
        return
    with open(env_path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key, value = key.strip(), value.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = value


_load_dotenv()


def get_token():
    token = os.environ.get("ADVBOX_TOKEN")
    if not token:
        print("Error: ADVBOX_TOKEN env var not set", file=sys.stderr)
        print("Generate a token at AdvBox → Configurações → Integrações e API", file=sys.stderr)
        sys.exit(1)
    return token


class _Pacer:
    """Simple token-bucket pacer for GET (30/min default)."""
    def __init__(self, rpm: int):
        self.interval = 60.0 / rpm if rpm > 0 else 0
        self.last = 0.0

    def wait(self):
        if self.interval <= 0:
            return
        elapsed = time.time() - self.last
        if elapsed < self.interval:
            time.sleep(self.interval - elapsed)
        self.last = time.time()


_SESSION = requests.Session()
_GET_PACER = _Pacer(DEFAULT_GET_RPM)


def advbox_request(method: str, path: str, params=None, json_body=None):
    token = get_token()
    url = f"{BASE_URL}{path}"
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Authorization": f"Bearer {token}",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AdvboxController/2.0",
    }

    if method.upper() == "GET":
        _GET_PACER.wait()

    try:
        resp = _SESSION.request(
            method=method.upper(),
            url=url,
            headers=headers,
            params=params,
            json=json_body,
            timeout=30,
        )
    except requests.RequestException as e:
        print(f"Network error: {e}", file=sys.stderr)
        sys.exit(2)

    if resp.status_code == 429:
        print("AdvBox 429 Too Many Requests — rate limit hit (GET 30/min, POST/PUT 500/day).", file=sys.stderr)
        print("Wait 60 seconds before retrying.", file=sys.stderr)
        sys.exit(3)
    if resp.status_code == 403:
        print("AdvBox 403 Forbidden (Cloudflare). Session cookies missing — should not happen with Session().", file=sys.stderr)
        print(f"Body: {resp.text[:400]}", file=sys.stderr)
        sys.exit(3)
    if resp.status_code == 401:
        print("AdvBox 401 — ADVBOX_TOKEN invalid or expired.", file=sys.stderr)
        sys.exit(4)
    if not resp.ok:
        try:
            err = resp.json()
        except Exception:
            err = {"raw": resp.text[:800]}
        print(f"AdvBox API error {resp.status_code}: {json.dumps(err, ensure_ascii=False)}", file=sys.stderr)
        sys.exit(5)

    if not resp.text:
        return None
    try:
        return resp.json()
    except ValueError:
        return resp.text


# ---------- guardrails ----------

def _validate_amount_br(amount: str, ctx: str):
    """V1/V2: amount must be BR string with comma, > 0, no dot."""
    if amount is None:
        return
    if not isinstance(amount, str):
        print(f"[{ctx}] --amount must be a string like '82,80' (got {type(amount).__name__})", file=sys.stderr)
        sys.exit(6)
    if "." in amount:
        print(f"[{ctx}] --amount contains '.' — AdvBox parses it as thousands separator (100× bug).", file=sys.stderr)
        print(f"         Use comma: '{amount.replace('.', ',')}'", file=sys.stderr)
        sys.exit(6)
    if not AMOUNT_BR_RE.match(amount):
        print(f"[{ctx}] --amount must match '^-?\\d+,\\d{{2}}$' — got '{amount}'", file=sys.stderr)
        sys.exit(6)
    try:
        val = float(amount.replace(",", "."))
    except ValueError:
        print(f"[{ctx}] --amount '{amount}' is not numeric", file=sys.stderr)
        sys.exit(6)
    if val <= 0:
        print(f"[{ctx}] --amount must be > 0 (AdvBox returns HTTP 500 on amount=0)", file=sys.stderr)
        sys.exit(6)


def _validate_transaction_payload(data: dict, ctx: str, is_update: bool = False):
    # V4: lawsuits_id requires customers_id
    if data.get("lawsuits_id") and not data.get("customers_id"):
        print(f"[{ctx}] lawsuits_id={data['lawsuits_id']} requires --customers-id (422 otherwise).", file=sys.stderr)
        sys.exit(6)
    # V6: competence format
    comp = data.get("competence")
    if comp and not COMPETENCE_RE.match(comp):
        print(f"[{ctx}] --competence must be MM/YYYY with leading zero (got '{comp}').", file=sys.stderr)
        sys.exit(6)
    # V5: date_payment not in the future
    dp = data.get("date_payment")
    if dp:
        try:
            if datetime.strptime(dp, "%Y-%m-%d").date() > date.today():
                print(f"[{ctx}] --date-payment cannot be in the future (got '{dp}').", file=sys.stderr)
                sys.exit(6)
        except ValueError:
            pass  # let API reject format
    # V7: PUT categories_id requires entry_type
    if is_update and data.get("categories_id") and not data.get("entry_type"):
        print(f"[{ctx}] --categories-id requires --entry-type on update (422 otherwise).", file=sys.stderr)
        sys.exit(6)
    # V8: description length (API quirk: >150 chars → HTTP 500 silencioso)
    desc = data.get("description", "") or ""
    if len(desc) > 150:
        print(
            f"[{ctx}] V8: --description excede 150 chars ({len(desc)}). "
            "AdvBox retorna HTTP 500 silenciosamente. Truncar ou encurtar antes de enviar.",
            file=sys.stderr,
        )
        sys.exit(6)
    # V9: caractere × U+00D7 na description (API quirk: → HTTP 500 silencioso)
    if "×" in desc:
        print(
            f"[{ctx}] V9: --description contém caractere × (U+00D7). "
            "AdvBox retorna HTTP 500 silenciosamente. Remover ou substituir antes de enviar.",
            file=sys.stderr,
        )
        sys.exit(6)
    # V10: PUT com date_due SEM competence zera competência no servidor (quirk AdvBox)
    if is_update and data.get("date_due") and not data.get("competence"):
        print(
            f"[{ctx}] V10: PUT com --date-due sem --competence vai ZERAR competence no servidor "
            "(quirk AdvBox documentado). Inclua --competence se quiser preservá-la.",
            file=sys.stderr,
        )
        # warning only — não bloqueia (pode ser intencional zerar competência)


# ---------- formatting ----------

def _format_value(key, value):
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)[:60]
    return str(value)[:80]


def print_table(items, resource):
    if not items:
        print("No results.")
        return
    fields = TABLE_FIELDS.get(resource)
    if not fields:
        fields = list(items[0].keys())[:6]
    rows = [[_format_value(f, item.get(f, "")) for f in fields] for item in items]
    widths = [max(len(f), max((len(r[i]) for r in rows), default=0)) for i, f in enumerate(fields)]
    sep = "+-" + "-+-".join("-" * w for w in widths) + "-+"
    header = "| " + " | ".join(f.ljust(widths[i]) for i, f in enumerate(fields)) + " |"
    print(sep); print(header); print(sep)
    for row in rows:
        print("| " + " | ".join(v.ljust(widths[i]) for i, v in enumerate(row)) + " |")
    print(sep)
    print(f"\n{len(items)} results")


def _extract_list(result):
    if isinstance(result, list):
        return result
    if isinstance(result, dict):
        return result.get("data", [])
    return []


def _output(result, resource, as_json):
    if as_json or not isinstance(result, (list, dict)):
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return
    items = _extract_list(result)
    if items and resource in TABLE_FIELDS:
        print_table(items, resource)
        if isinstance(result, dict):
            total = result.get("totalCount")
            if total is not None and total > len(items):
                print(f"(showing {len(items)} of {total} — use --limit/--offset)")
    else:
        print(json.dumps(result, indent=2, ensure_ascii=False))


# ---------- command handlers ----------

def cmd_customers(args):
    if args.action == "list":
        params = {"limit": args.limit, "offset": args.offset}
        for k in ["name", "identification", "phone", "email", "city", "state",
                  "document", "occupation", "created_start", "created_end"]:
            v = getattr(args, k, None)
            if v is not None:
                params[k] = v
        if getattr(args, "birthdays", False):
            params["birthdays"] = True
        _output(advbox_request("GET", "/customers", params=params), "customers", args.json)
    elif args.action == "birthdays":
        params = {}
        if getattr(args, "month", None):
            params["month"] = args.month
        _output(advbox_request("GET", "/customers/birthdays", params=params or None), "customers", args.json)
    elif args.action == "get":
        _output(advbox_request("GET", f"/customers/{args.id}"), "customers", True)
    elif args.action == "create":
        data = {k: v for k, v in {
            "name": args.name, "identification": args.identification,
            "email": args.email, "phone": args.phone,
        }.items() if v is not None}
        if not data.get("name"):
            print("create customers: --name is required", file=sys.stderr); sys.exit(6)
        _output(advbox_request("POST", "/customers", json_body=data), "customers", True)
    elif args.action == "update":
        data = {k: v for k, v in {
            "name": args.name, "identification": args.identification,
            "email": args.email, "phone": args.phone,
        }.items() if v is not None}
        if not data:
            print("update customers: pass at least one field", file=sys.stderr); sys.exit(6)
        _output(advbox_request("PUT", f"/customers/{args.id}", json_body=data), "customers", True)


def cmd_lawsuits(args):
    if args.action == "list":
        params = {"limit": args.limit, "offset": args.offset}
        for k in ["process_number", "customers_id", "status", "competence",
                  "responsible_user", "users_id", "stages_id", "type_lawsuits_id",
                  "created_start", "created_end", "deadline_start", "deadline_end",
                  "search", "origin_id", "departments_id"]:
            v = getattr(args, k, None)
            if v is not None:
                params[k] = v
        _output(advbox_request("GET", "/lawsuits", params=params), "lawsuits", args.json)
    elif args.action == "get":
        _output(advbox_request("GET", f"/lawsuits/{args.id}"), "lawsuits", True)
    elif args.action == "create":
        data = {k: v for k, v in {
            "customers_id": args.customers_id,
            "users_id": args.users_id,
            "stages_id": args.stages_id,
            "type_lawsuits_id": args.type_lawsuits_id,
            "process_number": args.process_number,
            "notes": args.notes,
            "competence": args.competence,
            "origin_id": getattr(args, "origin_id", None),
            "departments_id": getattr(args, "departments_id", None),
        }.items() if v is not None}
        for req in ["customers_id", "users_id", "stages_id", "type_lawsuits_id"]:
            if not data.get(req):
                print(f"create lawsuits: --{req.replace('_', '-')} is required", file=sys.stderr); sys.exit(6)
        _output(advbox_request("POST", "/lawsuits", json_body=data), "lawsuits", True)
    elif args.action == "update":
        data = {k: v for k, v in {
            "process_number": getattr(args, "process_number", None),
            "notes": getattr(args, "notes", None),
            "status": getattr(args, "status", None),
            "competence": getattr(args, "competence", None),
            "stages_id": getattr(args, "stages_id", None),
            "users_id": getattr(args, "users_id", None),
            "type_lawsuits_id": getattr(args, "type_lawsuits_id", None),
            "origin_id": getattr(args, "origin_id", None),
            "departments_id": getattr(args, "departments_id", None),
        }.items() if v is not None}
        comp = data.get("competence")
        if comp and not COMPETENCE_RE.match(comp):
            print("update lawsuits: --competence must be MM/YYYY", file=sys.stderr); sys.exit(6)
        if not data:
            print("update lawsuits: pass at least one field", file=sys.stderr); sys.exit(6)
        _output(advbox_request("PUT", f"/lawsuits/{args.id}", json_body=data), "lawsuits", True)
    elif args.action == "timeline":
        _output(advbox_request("GET", f"/lawsuits/{args.id}/timeline"), "lawsuits", True)
    elif args.action == "documents":
        _output(advbox_request("GET", f"/lawsuits/{args.id}/documents"), "lawsuits", True)
    elif args.action == "history":
        params = {}
        if getattr(args, "status", None):
            params["status"] = args.status
        _output(advbox_request("GET", f"/history/{args.id}", params=params or None), "lawsuits", True)
    elif args.action == "movement-create":
        data = {k: v for k, v in {
            "lawsuits_id": args.lawsuits_id,
            "description": args.description,
            "date": args.date,
        }.items() if v is not None}
        for req in ["lawsuits_id", "description", "date"]:
            if not data.get(req):
                print(f"movement-create: --{req.replace('_', '-')} is required", file=sys.stderr); sys.exit(6)
        _output(advbox_request("POST", "/lawsuits/movement", json_body=data), "lawsuits", True)


def cmd_posts(args):
    if args.action == "list":
        params = {"limit": args.limit, "offset": args.offset}
        if args.lawsuits_id: params["lawsuits_id"] = args.lawsuits_id
        # deadline_start/_end filters by task deadline — NOT date_start/date_end (old handler bug).
        if args.deadline_start: params["deadline_start"] = args.deadline_start
        if args.deadline_end: params["deadline_end"] = args.deadline_end
        # created_start/_end filters by task creation date. Both required together.
        if args.created_start: params["created_start"] = args.created_start
        if args.created_end: params["created_end"] = args.created_end
        # completed_start/_end returns ONLY completed tasks in the range. Both required together.
        if args.completed_start: params["completed_start"] = args.completed_start
        if args.completed_end: params["completed_end"] = args.completed_end
        # user_id / user_name return ONLY tasks where that user is still PENDING (not completed).
        if args.user_id: params["user_id"] = args.user_id
        if args.user_name: params["user_name"] = args.user_name
        if args.task_id: params["task_id"] = args.task_id
        if args.status: params["status"] = args.status
        _output(advbox_request("GET", "/posts", params=params), "posts", args.json)
    elif args.action == "get":
        _output(advbox_request("GET", f"/posts/{args.id}"), "posts", True)
    elif args.action == "create":
        guests = [int(g.strip()) for g in args.guests.split(",")] if args.guests else [args.from_user]
        data = {k: v for k, v in {
            "from": args.from_user,
            "guests": guests,
            "tasks_id": args.tasks_id,
            "start_date": args.start_date,
            "end_date": args.end_date,
            "start_time": args.start_time,
            "end_time": args.end_time,
            "date_deadline": args.date_deadline,
            "lawsuits_id": args.lawsuits_id,
            "local": args.local,
            "comments": args.comments,
        }.items() if v is not None}
        # Boolean flags — only include when explicitly passed (store_true, default=None)
        if args.urgent is not None: data["urgent"] = True
        if args.important is not None: data["important"] = True
        if args.display_schedule is not None: data["display_schedule"] = True
        for req in ["from", "tasks_id", "start_date"]:
            if req not in data:
                print(f"create posts: --{req.replace('_', '-')} is required", file=sys.stderr); sys.exit(6)
        _output(advbox_request("POST", "/posts", json_body=data), "posts", True)


def cmd_publications(args):
    # GET /publications/{lawsuit_id} — path param (not query string)
    params = {}
    if args.start: params["start"] = args.start
    if args.end: params["end"] = args.end
    if getattr(args, "origin", None): params["origin"] = args.origin
    _output(advbox_request("GET", f"/publications/{args.lawsuit_id}", params=params or None),
            "publications", args.json)


def cmd_transactions(args):
    if args.action == "list":
        params = {"limit": args.limit, "offset": args.offset}
        for k_cli, k_api in [
            ("users_id", "users_id"), ("entry_type", "entry_type"),
            ("debit_account", "debit_account"), ("categories_id", "categories_id"),
            ("cost_centers_id", "cost_centers_id"), ("customers_id", "customers_id"),
            ("lawsuits_id", "lawsuits_id"), ("lawsuit_id", "lawsuit_id"),
            ("competence", "competence"),
            ("competence_start", "competence_start"), ("competence_end", "competence_end"),
            ("date_due_start", "date_due_start"), ("date_due_end", "date_due_end"),
            ("date_payment_start", "date_payment_start"), ("date_payment_end", "date_payment_end"),
            ("created_start", "created_start"), ("created_end", "created_end"),
            ("status", "status"),
            ("description", "description"), ("category", "category"),
            ("responsible", "responsible"), ("customer_name", "customer_name"),
            ("customer_identification", "customer_identification"),
            ("debit_bank", "debit_bank"), ("cost_center", "cost_center"),
            ("process_number", "process_number"), ("protocol_number", "protocol_number"),
        ]:
            v = getattr(args, k_cli, None)
            if v is not None:
                params[k_api] = v
        _output(advbox_request("GET", "/transactions", params=params), "transactions", args.json)
    elif args.action == "get":
        _output(advbox_request("GET", f"/transactions/{args.id}"), "transactions", True)
    elif args.action == "create":
        data = {k: v for k, v in {
            "users_id": args.users_id, "entry_type": args.entry_type,
            "debit_account": args.debit_account, "categories_id": args.categories_id,
            "cost_centers_id": args.cost_centers_id, "customers_id": args.customers_id,
            "lawsuits_id": args.lawsuits_id, "sectors_id": args.sectors_id,
            "amount": args.amount, "date_due": args.date_due,
            "date_payment": args.date_payment, "description": args.description,
            "competence": args.competence,
        }.items() if v is not None}
        required = ["users_id", "entry_type", "debit_account", "categories_id",
                    "cost_centers_id", "amount", "date_due"]
        missing = [r for r in required if r not in data]
        if missing:
            print(f"create transactions: missing required fields {missing}", file=sys.stderr); sys.exit(6)
        _validate_amount_br(data["amount"], "create_transaction")
        _validate_transaction_payload(data, "create_transaction", is_update=False)
        _output(advbox_request("POST", "/transactions", json_body=data), "transactions", True)
    elif args.action == "update":
        data = {k: v for k, v in {
            "entry_type": args.entry_type, "categories_id": args.categories_id,
            "amount": args.amount, "date_due": args.date_due,
            "date_payment": args.date_payment, "description": args.description,
            "competence": args.competence,
        }.items() if v is not None}
        if not data:
            print("update transactions: pass at least one field", file=sys.stderr); sys.exit(6)
        if "amount" in data:
            _validate_amount_br(data["amount"], f"update_transaction({args.id})")
        _validate_transaction_payload(data, f"update_transaction({args.id})", is_update=True)
        _output(advbox_request("PUT", f"/transactions/{args.id}", json_body=data), "transactions", True)
    elif args.action == "delete":
        _output(advbox_request("DELETE", f"/transactions/{args.id}"), "transactions", True)


def cmd_settings(args):
    result = advbox_request("GET", "/settings")
    if args.section and isinstance(result, dict):
        cursor = result
        for part in args.section.split("."):
            if not isinstance(cursor, dict) or part not in cursor:
                print(f"section '{args.section}' not found", file=sys.stderr); sys.exit(6)
            cursor = cursor[part]
        print(json.dumps(cursor, indent=2, ensure_ascii=False))
    else:
        print(json.dumps(result, indent=2, ensure_ascii=False))


def cmd_last_movements(args):
    params = {"limit": args.limit, "offset": args.offset}
    _output(advbox_request("GET", "/last_movements", params=params), "last_movements", args.json)


# ---------- argparse ----------

def build_parser():
    p = argparse.ArgumentParser(description="Query AdvBox via REST API v1")
    sub = p.add_subparsers(dest="resource", required=True)

    # ── customers ──────────────────────────────────────────────────────────────
    c = sub.add_parser("customers").add_subparsers(dest="action", required=True)

    c_list = c.add_parser("list")
    c_list.add_argument("--limit", type=int, default=20)
    c_list.add_argument("--offset", type=int, default=0)
    c_list.add_argument("--name")
    c_list.add_argument("--identification")
    c_list.add_argument("--phone")
    c_list.add_argument("--email")
    c_list.add_argument("--city")
    c_list.add_argument("--state")
    c_list.add_argument("--document")
    c_list.add_argument("--occupation")
    c_list.add_argument("--birthdays", action="store_true", help="Filter customers with birthday this month")
    c_list.add_argument("--created-start", dest="created_start", help="YYYY-MM-DD")
    c_list.add_argument("--created-end", dest="created_end", help="YYYY-MM-DD")
    c_list.add_argument("--json", action="store_true")

    c_birthdays = c.add_parser("birthdays")
    c_birthdays.add_argument("--month", type=int, help="Month (1-12)")
    c_birthdays.add_argument("--json", action="store_true")

    c_get = c.add_parser("get")
    c_get.add_argument("id")

    c_create = c.add_parser("create")
    c_create.add_argument("--name", required=True)
    c_create.add_argument("--identification")
    c_create.add_argument("--email")
    c_create.add_argument("--phone")

    c_update = c.add_parser("update")
    c_update.add_argument("id")
    c_update.add_argument("--name")
    c_update.add_argument("--identification")
    c_update.add_argument("--email")
    c_update.add_argument("--phone")

    # ── lawsuits ───────────────────────────────────────────────────────────────
    l = sub.add_parser("lawsuits").add_subparsers(dest="action", required=True)

    l_list = l.add_parser("list")
    l_list.add_argument("--limit", type=int, default=20)
    l_list.add_argument("--offset", type=int, default=0)
    l_list.add_argument("--process-number", dest="process_number")
    l_list.add_argument("--customers-id", dest="customers_id", type=int)
    l_list.add_argument("--users-id", dest="users_id", type=int)
    l_list.add_argument("--status")
    l_list.add_argument("--competence")
    l_list.add_argument("--responsible-user", dest="responsible_user", type=int)
    l_list.add_argument("--stages-id", dest="stages_id", type=int)
    l_list.add_argument("--type-lawsuits-id", dest="type_lawsuits_id", type=int)
    l_list.add_argument("--created-start", dest="created_start", help="YYYY-MM-DD")
    l_list.add_argument("--created-end", dest="created_end", help="YYYY-MM-DD")
    l_list.add_argument("--deadline-start", dest="deadline_start", help="YYYY-MM-DD")
    l_list.add_argument("--deadline-end", dest="deadline_end", help="YYYY-MM-DD")
    l_list.add_argument("--search", help="Text search")
    l_list.add_argument("--origin-id", dest="origin_id", type=int)
    l_list.add_argument("--departments-id", dest="departments_id", type=int)
    l_list.add_argument("--json", action="store_true")

    l_get = l.add_parser("get")
    l_get.add_argument("id")

    l_create = l.add_parser("create")
    l_create.add_argument("--customers-id", dest="customers_id", type=int, required=True)
    l_create.add_argument("--users-id", dest="users_id", type=int, required=True)
    l_create.add_argument("--stages-id", dest="stages_id", type=int, required=True)
    l_create.add_argument("--type-lawsuits-id", dest="type_lawsuits_id", type=int, required=True)
    l_create.add_argument("--process-number", dest="process_number")
    l_create.add_argument("--notes")
    l_create.add_argument("--competence")
    l_create.add_argument("--origin-id", dest="origin_id", type=int)
    l_create.add_argument("--departments-id", dest="departments_id", type=int)

    l_update = l.add_parser("update")
    l_update.add_argument("id")
    l_update.add_argument("--process-number", dest="process_number")
    l_update.add_argument("--notes")
    l_update.add_argument("--status")
    l_update.add_argument("--competence")
    l_update.add_argument("--stages-id", dest="stages_id", type=int)
    l_update.add_argument("--users-id", dest="users_id", type=int)
    l_update.add_argument("--type-lawsuits-id", dest="type_lawsuits_id", type=int)
    l_update.add_argument("--origin-id", dest="origin_id", type=int)
    l_update.add_argument("--departments-id", dest="departments_id", type=int)

    l.add_parser("timeline").add_argument("id")
    l.add_parser("documents").add_argument("id")

    l_history = l.add_parser("history")
    l_history.add_argument("id", help="Lawsuit ID")
    l_history.add_argument("--status")
    l_history.add_argument("--json", action="store_true")

    l_mv = l.add_parser("movement-create")
    l_mv.add_argument("--lawsuits-id", dest="lawsuits_id", type=int, required=True)
    l_mv.add_argument("--description", required=True)
    l_mv.add_argument("--date", required=True, help="YYYY-MM-DD")

    # ── posts ──────────────────────────────────────────────────────────────────
    po = sub.add_parser("posts").add_subparsers(dest="action", required=True)

    po_list = po.add_parser("list")
    po_list.add_argument("--limit", type=int, default=20)
    po_list.add_argument("--offset", type=int, default=0)
    po_list.add_argument("--lawsuits-id", dest="lawsuits_id", type=int)
    po_list.add_argument("--deadline-start", dest="deadline_start",
                         help="YYYY-MM-DD — filters by task deadline (prazos fatais)")
    po_list.add_argument("--deadline-end", dest="deadline_end",
                         help="YYYY-MM-DD — use with --deadline-start")
    po_list.add_argument("--created-start", dest="created_start",
                         help="YYYY-MM-DD — filter by creation date")
    po_list.add_argument("--created-end", dest="created_end",
                         help="YYYY-MM-DD — use with --created-start")
    po_list.add_argument("--completed-start", dest="completed_start",
                         help="YYYY-MM-DD — returns ONLY completed tasks (produtividade)")
    po_list.add_argument("--completed-end", dest="completed_end",
                         help="YYYY-MM-DD — use with --completed-start")
    po_list.add_argument("--user-id", dest="user_id", type=int,
                         help="Returns ONLY tasks where this user is still PENDING")
    po_list.add_argument("--user-name", dest="user_name",
                         help="Returns ONLY tasks where this user is still PENDING")
    po_list.add_argument("--task-id", dest="task_id", type=int,
                         help="Filter by task type ID")
    po_list.add_argument("--status")
    po_list.add_argument("--json", action="store_true")

    po_get = po.add_parser("get")
    po_get.add_argument("id")

    po_create = po.add_parser("create")
    po_create.add_argument("--from-user", dest="from_user", type=int, required=True,
                           help="Creator user ID (maps to 'from' in API)")
    po_create.add_argument("--guests",
                           help="Comma-separated user IDs to assign (defaults to --from-user)")
    po_create.add_argument("--tasks-id", dest="tasks_id", type=int, required=True,
                           help="Task type ID (from settings task_types)")
    po_create.add_argument("--start-date", dest="start_date", required=True, help="YYYY-MM-DD")
    po_create.add_argument("--end-date", dest="end_date", help="YYYY-MM-DD")
    po_create.add_argument("--start-time", dest="start_time", help="HH:MM")
    po_create.add_argument("--end-time", dest="end_time", help="HH:MM")
    po_create.add_argument("--date-deadline", dest="date_deadline",
                           help="YYYY-MM-DD — prazo fatal desta tarefa")
    po_create.add_argument("--lawsuits-id", dest="lawsuits_id", type=int)
    po_create.add_argument("--local")
    po_create.add_argument("--comments")
    po_create.add_argument("--urgent", action="store_true", default=None)
    po_create.add_argument("--important", action="store_true", default=None)
    po_create.add_argument("--display-schedule", dest="display_schedule",
                           action="store_true", default=None)

    # ── publications ───────────────────────────────────────────────────────────
    # GET /publications/{lawsuit_id} — lawsuit_id is a required path param
    pu = sub.add_parser("publications")
    pu.add_argument("lawsuit_id", type=int, help="Lawsuit ID (required path param)")
    pu.add_argument("--start", help="YYYY-MM-DD")
    pu.add_argument("--end", help="YYYY-MM-DD")
    pu.add_argument("--origin", help="Publication origin filter (DOU, DJRS, etc)")
    pu.add_argument("--json", action="store_true")

    # ── transactions ───────────────────────────────────────────────────────────
    t = sub.add_parser("transactions").add_subparsers(dest="action", required=True)

    t_list = t.add_parser("list")
    t_list.add_argument("--limit", type=int, default=20)
    t_list.add_argument("--offset", type=int, default=0)
    t_list.add_argument("--users-id", dest="users_id", type=int)
    t_list.add_argument("--entry-type", dest="entry_type", choices=["income", "expense"])
    t_list.add_argument("--debit-account", dest="debit_account", type=int)
    t_list.add_argument("--categories-id", dest="categories_id", type=int)
    t_list.add_argument("--cost-centers-id", dest="cost_centers_id", type=int)
    t_list.add_argument("--customers-id", dest="customers_id", type=int)
    t_list.add_argument("--lawsuits-id", dest="lawsuits_id", type=int)
    t_list.add_argument("--lawsuit-id", dest="lawsuit_id", type=int,
                        help="Alternative lawsuit filter (singular form)")
    t_list.add_argument("--competence", help="MM/YYYY")
    t_list.add_argument("--competence-start", dest="competence_start", help="MM/YYYY")
    t_list.add_argument("--competence-end", dest="competence_end", help="MM/YYYY")
    t_list.add_argument("--date-due-start", dest="date_due_start", help="YYYY-MM-DD")
    t_list.add_argument("--date-due-end", dest="date_due_end", help="YYYY-MM-DD")
    t_list.add_argument("--date-payment-start", dest="date_payment_start", help="YYYY-MM-DD")
    t_list.add_argument("--date-payment-end", dest="date_payment_end", help="YYYY-MM-DD")
    t_list.add_argument("--created-start", dest="created_start", help="YYYY-MM-DD")
    t_list.add_argument("--created-end", dest="created_end", help="YYYY-MM-DD")
    t_list.add_argument("--status")
    t_list.add_argument("--description", help="Text search on description")
    t_list.add_argument("--category", help="Category name filter")
    t_list.add_argument("--responsible", help="Responsible user name filter")
    t_list.add_argument("--customer-name", dest="customer_name")
    t_list.add_argument("--customer-identification", dest="customer_identification")
    t_list.add_argument("--debit-bank", dest="debit_bank")
    t_list.add_argument("--cost-center", dest="cost_center")
    t_list.add_argument("--process-number", dest="process_number")
    t_list.add_argument("--protocol-number", dest="protocol_number")
    t_list.add_argument("--json", action="store_true")

    t_get = t.add_parser("get")
    t_get.add_argument("id")

    t_create = t.add_parser("create")
    t_create.add_argument("--users-id", dest="users_id", type=int, required=True)
    t_create.add_argument("--entry-type", dest="entry_type", choices=["income", "expense"], required=True)
    t_create.add_argument("--debit-account", dest="debit_account", type=int, required=True)
    t_create.add_argument("--categories-id", dest="categories_id", type=int, required=True)
    t_create.add_argument("--cost-centers-id", dest="cost_centers_id", type=int, required=True)
    t_create.add_argument("--amount", required=True, help="BR string, e.g. '82,80'")
    t_create.add_argument("--date-due", dest="date_due", required=True, help="YYYY-MM-DD")
    t_create.add_argument("--customers-id", dest="customers_id", type=int)
    t_create.add_argument("--lawsuits-id", dest="lawsuits_id", type=int)
    t_create.add_argument("--sectors-id", dest="sectors_id", type=int)
    t_create.add_argument("--description")
    t_create.add_argument("--date-payment", dest="date_payment", help="YYYY-MM-DD")
    t_create.add_argument("--competence", help="MM/YYYY")

    t_update = t.add_parser("update")
    t_update.add_argument("id")
    t_update.add_argument("--entry-type", dest="entry_type", choices=["income", "expense"])
    t_update.add_argument("--categories-id", dest="categories_id", type=int)
    t_update.add_argument("--amount", help="BR string, e.g. '82,80'")
    t_update.add_argument("--date-due", dest="date_due", help="YYYY-MM-DD")
    t_update.add_argument("--date-payment", dest="date_payment", help="YYYY-MM-DD")
    t_update.add_argument("--description")
    t_update.add_argument("--competence", help="MM/YYYY")

    t_delete = t.add_parser("delete")
    t_delete.add_argument("id")

    # ── settings ───────────────────────────────────────────────────────────────
    s = sub.add_parser("settings")
    s.add_argument("--section", help="Dot-path (e.g. 'financial.categories')")

    # ── last_movements ─────────────────────────────────────────────────────────
    lm = sub.add_parser("last_movements")
    lm.add_argument("--limit", type=int, default=20)
    lm.add_argument("--offset", type=int, default=0)
    lm.add_argument("--json", action="store_true")

    return p


HANDLERS = {
    "customers": cmd_customers,
    "lawsuits": cmd_lawsuits,
    "posts": cmd_posts,
    "publications": cmd_publications,
    "transactions": cmd_transactions,
    "settings": cmd_settings,
    "last_movements": cmd_last_movements,
}


def main():
    args = build_parser().parse_args()
    HANDLERS[args.resource](args)


if __name__ == "__main__":
    main()
