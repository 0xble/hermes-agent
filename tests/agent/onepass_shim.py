"""An offline ``onepass`` executable over a test's fake ``op``.

Hermes's 1Password code runs only ``onepass``. Several suites model provider behaviour (which
token answers for which account, which items exist, quota counting) with a fake ``op`` script.
``write_onepass_shim`` puts a ``onepass`` in front of that script that does what the real
onepass does with each command Hermes uses, by running the same ``op`` commands onepass runs:

- ``registry list --json``: a fixed registry, no ``op`` call.
- ``item list --json --categories LOGIN,CREDIT_CARD``: one ``op item list``, reshaped to onepass rows.
- ``item get <id> --vault <v> --field-metadata --json``: ``op item get`` for identity and websites,
  then a value-bearing ``op item get --reveal`` reduced to field shape with ``populated`` in place
  of every value.
- ``run --env-file F -- cmd``: one ``op item get --reveal`` per distinct item (``--otp`` for
  ``?attribute=otp``), values passed only in the child's environment.

Every ``onepass`` argv is appended to ``onepass_audit.jsonl`` beside the shim.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

DEFAULT_REGISTRY = [
    {"key": "personal", "domain": "my.1password.com", "selectors": ["my"]},
    {"key": "business", "domain": "business.example.com", "selectors": ["biz"]},
    {"key": "other", "domain": "other.example.com", "selectors": []},
]

_SHIM = r'''
import json, os, subprocess, sys
from pathlib import Path

here = Path(__file__).parent
OP = os.environ.get("ONEPASS_SHIM_OP") or %(op)r
REGISTRY = %(registry)r
args = sys.argv[1:]
with (here / "onepass_audit.jsonl").open("a") as stream:
    stream.write(json.dumps(args) + "\n")
if args[:1] == ["--account"]:
    args = args[2:]


def op(*argv):
    return subprocess.run([sys.executable, OP, *argv], capture_output=True, text=True, env=os.environ,
                          stdin=subprocess.DEVNULL)


def fail(proc):
    sys.stderr.write(proc.stderr)
    sys.exit(proc.returncode or 1)


if args[:2] == ["registry", "list"]:
    print(json.dumps(REGISTRY))
    sys.exit(0)
def onepass_row(r):
    return {"item_id": r.get("id"), "title": r.get("title"), "category": r.get("category"),
            "vault_id": (r.get("vault") or {}).get("id"), "updated_at": "",
            "urls": r.get("urls") or [], "additional_information": r.get("additional_information") or ""}


if args[:2] == ["item", "list"]:
    proc = op("item", "list", "--categories", "Login,Credit Card", "--format", "json")
    if proc.returncode:
        fail(proc)
    rows = json.loads(proc.stdout or "[]")
    cap = here / "list_cap"  # like onepass at --limit: drop the rest and say so on stderr
    if cap.exists() and len(rows) > int(cap.read_text()):
        hidden = len(rows) - int(cap.read_text())
        rows = rows[:int(cap.read_text())]
        sys.stderr.write("warning: %%d more item(s) not shown; results capped by --limit 1000\n" %% hidden)
    print(json.dumps([onepass_row(r) for r in rows]))
    sys.exit(0)
if args[:2] == ["item", "get"] and "--vault" not in args and "--field-metadata" not in args:
    # Metadata by exact ID across every vault (never values).
    proc = op("item", "list", "--categories", "Login,Credit Card", "--format", "json")
    if proc.returncode:
        fail(proc)
    match = [r for r in json.loads(proc.stdout or "[]") if r.get("id") == args[2]]
    if len(match) != 1:
        print("item_not_found", file=sys.stderr)
        sys.exit(4)
    print(json.dumps(onepass_row(match[0])))
    sys.exit(0)
if args[:2] == ["item", "get"] and "--field-metadata" in args:
    item_id, vault = args[2], args[args.index("--vault") + 1]
    proc = op("item", "get", item_id, "--vault", vault, "--format", "json")
    if proc.returncode:
        fail(proc)
    raw = json.loads(proc.stdout or "{}")
    # Like onepass: the live item must be the requested one, else item_not_found.
    if raw.get("id") != item_id or (raw.get("vault") or {}).get("id") != vault:
        print("item_not_found: item %%r was not found in live metadata" %% item_id, file=sys.stderr)
        sys.exit(4)
    shape = op("item", "get", item_id, "--vault", vault, "--format", "json", "--reveal")
    if shape.returncode:
        fail(shape)
    revealed = json.loads(shape.stdout or "{}")
    revealed_vault = (revealed.get("vault") or {}).get("id") if "vault" in revealed else (raw.get("vault") or {}).get("id")
    if revealed.get("id") != raw.get("id") or revealed_vault != (raw.get("vault") or {}).get("id"):
        print("shim: identity mismatch", file=sys.stderr)
        sys.exit(1)
    if raw.get("state", "ACTIVE") != "ACTIVE":
        print("item not found in vault", file=sys.stderr)
        sys.exit(1)
    raw["fields"] = revealed.get("fields")
    fields = []
    for i, f in enumerate(raw.get("fields") or []):
        if not isinstance(f, dict):
            continue
        value = f.get("value")
        row = {"id": f.get("id") or "field-%%d" %% i, "type": f.get("type") or "STRING",
               "purpose": f.get("purpose") or "", "populated": isinstance(value, str) and value != ""}
        if f.get("label"):
            row["label"] = f["label"]
        section = f.get("section")
        if isinstance(section, dict) and section.get("id"):
            row["section_id"] = section["id"]
        fields.append(row)
    print(json.dumps({"item_id": raw.get("id"), "title": raw.get("title"), "category": raw.get("category"),
                      "vault_id": (raw.get("vault") or {}).get("id"), "urls": raw.get("urls") or [],
                      "additional_information": raw.get("additional_information") or "", "fields": fields}))
    sys.exit(0)
if args[:1] == ["run"]:
    env_file = args[args.index("--env-file") + 1]
    child = args[args.index("--") + 1:]
    mapping = dict(line.split("=", 1) for line in Path(env_file).read_text().splitlines() if line)
    items, values = {}, {}
    for name, ref in mapping.items():
        ref, _, query = ref.partition("?")
        parts = ref[len("op://"):].split("/")
        vault, item_id, field_id = parts[0], parts[1], parts[-1]
        if query == "attribute=otp":
            proc = op("item", "get", item_id, "--vault", vault, "--otp")
            if proc.returncode:
                fail(proc)
            values[name] = proc.stdout.strip()
            continue
        if (vault, item_id) not in items:
            proc = op("item", "get", item_id, "--vault", vault, "--format", "json", "--reveal")
            if proc.returncode:
                fail(proc)
            items[(vault, item_id)] = json.loads(proc.stdout or "{}")
        fields = [f for i, f in enumerate(items[(vault, item_id)].get("fields") or [])
                  if isinstance(f, dict) and (f.get("id") or "field-%%d" %% i) == field_id]
        if len(fields) != 1 or not isinstance(fields[0].get("value"), str):
            print("[ERROR] could not read secret: isn't a field", file=sys.stderr)
            sys.exit(1)
        values[name] = fields[0]["value"]
    sys.exit(subprocess.call(child, env={**os.environ, **values}))
if args[:1] == ["read"]:
    print("shim: unexpected onepass read", file=sys.stderr)
    sys.exit(64)
print("shim: unexpected argv %%r" %% (args,), file=sys.stderr)
sys.exit(64)
'''


def write_onepass_shim(directory: Path, op: Path, registry=None) -> Path:
    shim = Path(directory) / "onepass"
    shim.write_text(f"#!{sys.executable}\n" + _SHIM % {"op": str(op), "registry": registry or DEFAULT_REGISTRY})
    shim.chmod(0o700)
    return shim


def onepass_calls(directory: Path) -> list[list[str]]:
    audit = Path(directory) / "onepass_audit.jsonl"
    return [json.loads(line) for line in audit.read_text().splitlines()] if audit.exists() else []


def onepass_verbs(directory: Path) -> list[list[str]]:
    """Provider-facing onepass calls with the leading ``--account <key>`` dropped (registry
    reads are local and omitted)."""
    calls = [argv[2:] if argv[:1] == ["--account"] else argv for argv in onepass_calls(directory)]
    return [argv for argv in calls if argv[:2] != ["registry", "list"]]
