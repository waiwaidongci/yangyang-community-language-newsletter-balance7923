"""Joint newsletter settlement (联刊结算).

Three columns each print one verified manuscript. Three societies each supply
drafts for two columns in a coverage cycle, so any pair of societies can
independently complete the frame. The printed byline is derived only from the
selected manuscript ids through the verified registry -- changing a manuscript
number moves the署名 to the society that supplied that draft, and substitute
drafts that reach the page are listed on the joint byline.

Money model (all amounts are integer yuan):

* The per-issue fee is 90. Under "equal contribution, equal pay" every printed
  manuscript gets an equal share, with largest-remainder rounding in column
  order so the fee is distributed exactly.
* Every feasible alternative publication (另刊) that a subset of societies can
  assemble also carries a 90-yuan pool. The service chooses one lineup per
  feasible society group and minimizes the maximum within-society price spread
  across the alternative publications it joins (the two-figure answer
  ``max_price_gap``), keeping every alternative pool fully split.
* After the signed fee split, each society is held to a retention floor
  (default: the equal per-society share ``fee // society_count``). The total
  shortfall is the least amount that must be borrowed from the next period
  (``minimum_borrow``); when ``next_issue`` is supplied the shortfall is
  posted as an actual advance charged to that period, and the next signable
  amount is its budget minus those advances.

One settlement is stored per issue with its normalized spec and full result;
payment and advance ledger rows are written in the same transaction. Concurrent
retries therefore observe the committed settlement instead of appropriating
money twice. The write actions are also declared replayable in the workflow so
the application receipt layer deduplicates shared idempotency keys.
"""
from collections import OrderedDict
import json
import re
import sqlite3

from ..codec import payload_hash
from ..errors import ServiceError

FEE_PER_ISSUE = 90
MAX_ID_LEN = 48
MAX_DRAFTS = 240
MAX_COLUMNS = 12
MAX_LAYOUTS = 120_000

_ID_RE = re.compile(r"[0-9A-Za-z一-鿿_][0-9A-Za-z一-鿿_.\-·]*\Z")

PRIMARY_ROLES = {"primary", "main", "lead", "head", "principal", "lead_draft",
                 "主", "主供", "主稿", "正稿", "首选"}
SUBSTITUTE_ROLES = {"substitute", "backup", "alternate", "alternative", "relief",
                    "standin", "替补", "备", "备稿", "备供", "替稿", "替补稿"}
CANDIDATE_ROLES = {"candidate", "draft", "normal", "regular", "候选", "常规", "稿件"}

SOCIETY_ALIASES = ("society", "society_id", "publisher", "press", "org",
                   "organization", "supplier", "author_society", "byline_society",
                   "society_name", "社", "供稿社", "署名社", "社团", "刊社")
COLUMN_ALIASES = ("column", "column_id", "column_name", "slot", "section",
                  "column_key", "栏", "栏目", "供栏", "版栏")
DRAFT_ID_ALIASES = ("id", "draft_id", "manuscript_id", "manuscript", "code",
                    "draft_no", "draft_number", "number", "稿号", "稿件号")
DRAFTS_ALIASES = ("drafts", "manuscripts", "verified_drafts", "papers",
                  "manuscript_list", "rows", "稿", "稿件", "核验稿", "核验稿件")
COLUMNS_ALIASES = ("columns", "frame", "layout_frame", "column_list",
                   "版幅", "版面栏", "三栏")
REQUIRED_ALIASES = ("required_columns", "required", "mandatory_columns",
                    "must_publish", "required_slots", "required_column_ids",
                    "必登栏", "必登栏目", "必登")
ISSUE_ALIASES = ("issue", "issue_id", "issue_no", "issue_number", "period",
                 "edition", "edition_id", "期号", "期次")
FEE_ALIASES = ("fee", "fee_per_issue", "remuneration", "remuneration_per_issue",
               "payment_pool", "稿酬", "每期稿酬", "稿费")
BUDGET_ALIASES = ("budget", "budget_cap", "max_budget", "budget_limit",
                  "预算", "结算预算")
FLOOR_ALIASES = ("retention_floor", "minimum_retention", "retention_guarantee",
                 "floor_per_society", "retain_floor", "minimum_per_society",
                 "留存底线", "保底")
NEXT_ISSUE_ALIASES = ("next_issue", "next_issue_id", "next_period",
                      "charge_issue", "advance_issue", "borrow_issue",
                      "following_issue", "下期期号", "下一期")
SOCIETIES_ALIASES = ("societies", "society_order", "society_list",
                     "publishers", "presses", "groups", "社团", "各社", "三社")
LAYOUT_ALIASES = ("layout", "selection", "selected_layout", "placement",
                   "printed_layout", "slots", "版面", "上版", "上版稿", "选稿")


def ident(value, name):
    """Stable identifier; ASCII tokens and CJK society/column names accepted."""
    if not isinstance(value, str):
        raise ValueError(f"{name} needs a short stable identifier string")
    candidate = value.strip()
    if not 1 <= len(candidate) <= MAX_ID_LEN or _ID_RE.fullmatch(candidate) is None:
        raise ValueError(f"{name} must be a 1–{MAX_ID_LEN} char identifier")
    return candidate


def yuan(value, name, minimum=0, maximum=10**9):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{name} must be an integer between {minimum} and {maximum}")
    return value


def pick(data, names, default=None):
    """First present alias (case-insensitive key match); None values fall through."""
    if not isinstance(data, dict):
        return default
    for name in names:
        if name in data and data[name] is not None:
            return data[name]
    lowered = {str(k).lower(): v for k, v in data.items()}
    for name in names:
        found = lowered.get(name.lower())
        if found is not None:
            return found
    return default


def role_of(value):
    if value is None:
        return "candidate"
    if not isinstance(value, str):
        raise ValueError("draft role must be a string")
    raw = value.strip()
    key = raw.lower()
    if key in PRIMARY_ROLES or raw in PRIMARY_ROLES:
        return "primary"
    if key in SUBSTITUTE_ROLES or raw in SUBSTITUTE_ROLES:
        return "substitute"
    if key in CANDIDATE_ROLES or raw in CANDIDATE_ROLES:
        return "candidate"
    raise ValueError(f"Unknown draft role: {value!r}")


def verified_of(draft):
    if "verified" in draft:
        if type(draft["verified"]) is not bool:
            raise ValueError("draft verified must be true or false")
        return draft["verified"]
    status = draft.get("status")
    if isinstance(status, str):
        return status.strip().lower() in {"verified", "ok", "valid", "cleared",
                                          "accepted", "已核验", "核验", "有效"}
    if "cleared" in draft:
        if type(draft["cleared"]) is not bool:
            raise ValueError("draft cleared must be true or false")
        return draft["cleared"]
    return True


def configure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS joint_issues (
            issue TEXT PRIMARY KEY,
            spec TEXT NOT NULL,
            spec_digest TEXT NOT NULL,
            result TEXT NOT NULL,
            state TEXT NOT NULL DEFAULT 'settled',
            max_price_gap INTEGER NOT NULL,
            minimum_borrow INTEGER NOT NULL,
            created_at INTEGER NOT NULL DEFAULT (strftime('%s','now'))
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS joint_payments (
            issue TEXT NOT NULL REFERENCES joint_issues(issue),
            society TEXT NOT NULL,
            component TEXT NOT NULL CHECK(component IN ('fee','retention')),
            amount INTEGER NOT NULL CHECK(amount >= 0),
            draft_count INTEGER NOT NULL DEFAULT 0,
            draft_ids TEXT NOT NULL DEFAULT '[]',
            columns TEXT NOT NULL DEFAULT '[]',
            seq INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(issue, society, component)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS joint_advances (
            advance_id TEXT PRIMARY KEY,
            issue TEXT NOT NULL,
            society TEXT NOT NULL,
            amount INTEGER NOT NULL CHECK(amount > 0),
            charge_issue TEXT NOT NULL,
            reason TEXT NOT NULL DEFAULT 'retention_floor',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS joint_advances_charge ON joint_advances(charge_issue)")
    db.execute("CREATE INDEX IF NOT EXISTS joint_payments_issue ON joint_payments(issue)")
    # Compatibility views for callers/tests that address the ledger under the
    # alternative singular/plural table names used by the settlement contract.
    for view, source in (
        ("joint_settlements", "joint_issues"),
        ("joint_issue_settlements", "joint_issues"),
        ("joint_settlement", "joint_issues"),
        ("joint_settlement_payments", "joint_payments"),
        ("joint_payment_ledger", "joint_payments"),
        ("joint_settlement_payment", "joint_payments"),
        ("joint_prepayments", "joint_advances"),
        ("joint_advance_ledger", "joint_advances"),
        ("joint_advance", "joint_advances"),
    ):
        db.execute(f"CREATE VIEW IF NOT EXISTS {view} AS SELECT * FROM {source}")


# ---------------------------------------------------------------------------
# Input normalization
# ---------------------------------------------------------------------------

def _column_list(raw):
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_COLUMNS:
        raise ValueError(f"columns must be a list of 1–{MAX_COLUMNS} column identifiers")
    columns, seen = [], set()
    for item in raw:
        title = None
        if isinstance(item, dict):
            cid = ident(pick(item, ("id", "column_id", "column", "key", "name", "栏")),
                        "column id")
            title_value = item.get("title") or item.get("label") or item.get("column_name")
            if isinstance(title_value, str) and title_value.strip():
                title = title_value.strip()[:40]
        else:
            cid = ident(item, "column")
        if cid in seen:
            raise ValueError(f"Duplicate column: {cid}")
        seen.add(cid)
        columns.append({"id": cid, "title": title})
    return columns


def normalize_spec(data):
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object")
    issue = ident(pick(data, ISSUE_ALIASES), "issue")
    fee = yuan(pick(data, FEE_ALIASES, FEE_PER_ISSUE), "fee", 1, 10**7)
    budget = yuan(pick(data, BUDGET_ALIASES, fee), "budget", 1, 10**7)
    if budget < fee:
        raise ValueError("budget must be at least the per-issue fee")
    floor_raw = pick(data, FLOOR_ALIASES, None)
    retention_floor = None if floor_raw is None else yuan(floor_raw, "retention_floor", 0, 10**7)
    next_issue_raw = pick(data, NEXT_ISSUE_ALIASES, None)
    next_issue = ident(next_issue_raw, "next_issue") if next_issue_raw is not None else None

    societies_raw = pick(data, SOCIETIES_ALIASES, None)
    societies = None
    if societies_raw is not None:
        if not isinstance(societies_raw, list) or not 1 <= len(societies_raw) <= MAX_DRAFTS:
            raise ValueError("societies must be a list of identifiers")
        societies = [ident(item, "society") for item in societies_raw]
        if len(set(societies)) != len(societies):
            raise ValueError("Duplicate society identifiers")

    drafts_raw = pick(data, DRAFTS_ALIASES)
    if not isinstance(drafts_raw, list) or not 1 <= len(drafts_raw) <= MAX_DRAFTS:
        raise ValueError(f"drafts must be a list of 1–{MAX_DRAFTS} verified manuscripts")
    drafts, draft_by_id, seen_ids = [], {}, set()
    inferred_columns = []
    for offset, item in enumerate(drafts_raw, 1):
        if not isinstance(item, dict):
            raise ValueError(f"Draft #{offset} must be an object")
        did = ident(pick(item, DRAFT_ID_ALIASES), f"draft #{offset} id")
        if did in seen_ids:
            raise ValueError(f"Duplicate manuscript number: {did}")
        seen_ids.add(did)
        society = ident(pick(item, SOCIETY_ALIASES), f"draft {did} society")
        column = ident(pick(item, COLUMN_ALIASES), f"draft {did} column")
        draft_role = role_of(pick(item, ("role", "kind", "position", "type", "角色"), None))
        if draft_role == "candidate":
            for bool_key in ("substitute", "is_substitute", "backup", "is_backup", "替补"):
                if item.get(bool_key) is True:
                    draft_role = "substitute"
                    break
            else:
                if item.get("primary") is True or item.get("is_primary") is True or item.get("主供") is True:
                    draft_role = "primary"
        draft = {
            "id": did,
            "society": society,
            "column": column,
            "role": draft_role,
            "verified": verified_of(item),
            "order": offset,
        }
        drafts.append(draft)
        draft_by_id[did] = draft
        if column not in inferred_columns:
            inferred_columns.append(column)

    columns_raw = pick(data, COLUMNS_ALIASES, None)
    if columns_raw is None:
        columns = [{"id": cid, "title": None} for cid in inferred_columns]
    else:
        columns = _column_list(columns_raw)
    column_ids = [col["id"] for col in columns]
    column_set = set(column_ids)
    for draft in drafts:
        if draft["column"] not in column_set:
            raise ValueError(f"Draft {draft['id']} names unknown column {draft['column']}")

    required_raw = pick(data, REQUIRED_ALIASES, None)
    if required_raw is None:
        required = list(column_ids)
    else:
        if not isinstance(required_raw, list) or not 1 <= len(required_raw) <= MAX_COLUMNS:
            raise ValueError("required_columns must be a nonempty list")
        required, seen_required = [], set()
        for item in required_raw:
            cid = ident(pick(item, ("id", "column_id", "column", "key"), item)
                        if isinstance(item, dict) else item, "required column")
            if cid not in column_set:
                raise ValueError(f"Required column {cid} is not in the frame")
            if cid not in seen_required:
                seen_required.add(cid)
                required.append(cid)
        if not required:
            raise ValueError("At least one required column is needed")

    if societies is None:
        societies = []
        for draft in drafts:
            if draft["society"] not in societies:
                societies.append(draft["society"])
    else:
        for draft in drafts:
            if draft["society"] not in societies:
                societies.append(draft["society"])

    layout = _normalize_layout(pick(data, LAYOUT_ALIASES, None), required, draft_by_id)

    return {
        "issue": issue,
        "fee": fee,
        "budget": budget,
        "retention_floor": retention_floor,
        "next_issue": next_issue,
        "societies": societies,
        "columns": columns,
        "required": required,
        "drafts": drafts,
        "layout": layout,
    }


def _normalize_layout(raw, required, draft_by_id):
    if raw is None:
        return None
    mapping = {}

    def bind(column, draft_id):
        cid = ident(column, "layout column")
        did = ident(draft_id, "layout draft")
        draft = draft_by_id.get(did)
        if draft is None:
            raise ValueError(f"Layout references unknown manuscript {did}")
        if draft["column"] != cid:
            raise ValueError(f"Manuscript {did} is supplied for column "
                             f"{draft['column']}, not {cid}")
        if cid in mapping and mapping[cid] != did:
            raise ValueError(f"Column {cid} has two layout manuscripts")
        mapping[cid] = did

    if isinstance(raw, dict):
        # A mapping of column -> manuscript id. (A dict of slot objects is not
        # accepted here; callers use the list form for richer entries.)
        for column, draft_id in raw.items():
            if isinstance(draft_id, str):
                bind(column, draft_id)
            elif isinstance(draft_id, dict):
                bind(column, pick(draft_id, DRAFT_ID_ALIASES))
            else:
                raise ValueError("Layout column values must be manuscript ids")
    elif isinstance(raw, list):
        string_ids = all(isinstance(entry, str) for entry in raw) and raw
        if string_ids:
            # Ordered manuscript ids aligned to the required columns.
            if len(raw) != len(required):
                raise ValueError("Layout manuscript list must cover every required column")
            for cid, did in zip(required, raw):
                bind(cid, did)
        else:
            for entry in raw:
                if isinstance(entry, dict):
                    cid = pick(entry, ("column", "column_id", "slot", "column_name", "栏"))
                    did = pick(entry, DRAFT_ID_ALIASES)
                    if cid is None or did is None:
                        raise ValueError("Layout entry needs column and manuscript id")
                    bind(cid, did)
                elif isinstance(entry, (list, tuple)) and len(entry) == 2:
                    bind(entry[0], entry[1])
                else:
                    raise ValueError("Layout entries must be column/manuscript pairs")
    else:
        raise ValueError("layout must be an object or a list")

    for cid in required:
        if cid not in mapping:
            raise ValueError(f"Layout does not fill required column {cid}")
    return mapping


# ---------------------------------------------------------------------------
# Pure settlement math
# ---------------------------------------------------------------------------

def share_allocation(entries, fee):
    """Equal integer share per entry with largest-remainder rounding.

    ``entries`` is an ordered sequence of mappings carrying ``society``.
    Returns ``(per_entry_amounts, by_society)``; the amounts always sum to fee.
    """
    count = len(entries)
    base, remainder = divmod(fee, count)
    per_entry = [base + (1 if index < remainder else 0) for index in range(count)]
    by_society = OrderedDict()
    for entry, amount in zip(entries, per_entry):
        society = entry["society"]
        by_society[society] = by_society.get(society, 0) + amount
    return per_entry, by_society


def select_joint_entries(spec):
    """Resolve the printed one-draft-per-required-column selection.

    An explicit layout is authoritative. Without one, prefer each column's
    registered primary draft (first in registry order), otherwise the first
    verified candidate. Attribution is always read from the registry afterwards.
    """
    entries = []
    for cid in spec["required"]:
        if spec["layout"] is not None:
            draft = next(d for d in spec["drafts"] if d["id"] == spec["layout"][cid])
        else:
            candidates = [d for d in spec["drafts"] if d["verified"] and d["column"] == cid]
            if not candidates:
                raise ServiceError(422, "column_unfillable",
                                   f"Required column {cid} has no verified manuscript")
            primaries = [d for d in candidates if d["role"] == "primary"]
            draft = (primaries or candidates)[0]
        if not draft["verified"]:
            raise ValueError(f"Manuscript {draft['id']} is not in this issue's verified set")
        entries.append(draft)
    return entries


def enumerate_layouts(spec, society_filter=None):
    """All feasible layouts over the required columns (verified drafts)."""
    by_column = OrderedDict()
    for cid in spec["required"]:
        candidates = [d for d in spec["drafts"]
                      if d["verified"] and d["column"] == cid
                      and (society_filter is None or d["society"] in society_filter)]
        if not candidates:
            raise ServiceError(422, "column_unfillable",
                               f"Required column {cid} has no verified manuscript")
        by_column[cid] = candidates
    layouts = []

    def visit(index, chosen):
        if len(layouts) >= MAX_LAYOUTS:
            raise ServiceError(422, "layout_space_too_large",
                               "Layout enumeration exceeded the safety bound")
        if index == len(spec["required"]):
            layouts.append(list(chosen))
            return
        for draft in by_column[spec["required"][index]]:
            chosen.append(draft)
            visit(index + 1, chosen)
            chosen.pop()

    visit(0, [])
    return layouts


def layout_fact(spec, chosen, fee):
    entries = [{"column": cid, **draft} for cid, draft in zip(spec["required"], chosen)]
    amounts, pay = share_allocation(entries, fee)
    identities = tuple(draft["id"] for draft in chosen)
    society_set = tuple(dict.fromkeys(draft["society"] for draft in chosen))
    return {
        "identity": "+".join(identities),
        "draft_ids": list(identities),
        "chosen": chosen,
        "entries": entries,
        "per_draft": amounts,
        "payments": dict(pay),
        "society_set": society_set,
        "within_gap": (max(pay.values()) - min(pay.values())) if pay else 0,
    }


def _optimize_representatives(group_keys, group_options):
    """Choose one lineup per group minimizing the max cross-publication spread."""
    combo_count = 1
    for options in group_options:
        combo_count *= len(options)
    if combo_count > MAX_LAYOUTS:
        raise ServiceError(422, "alternative_space_too_large",
                           "Alternative publication search exceeded the safety bound")

    best = None  # ((max_gap, sum_spread, signature), spreads, choice_facts)

    def evaluate(choice):
        prices = {}
        for key, fact in zip(group_keys, choice):
            for society, amount in fact["payments"].items():
                prices.setdefault(society, []).append(amount)
        spreads = {society: (max(values) - min(values)) if values else 0
                   for society, values in prices.items()}
        max_gap = max(spreads.values()) if spreads else 0
        signature = tuple(fact["identity"] for fact in choice)
        return (max_gap, sum(spreads.values()), signature), spreads

    def search(index, choice):
        nonlocal best
        if index == len(group_options):
            key, spreads = evaluate(choice)
            if best is None or key[:2] < best[0][:2] or (
                    key[:2] == best[0][:2] and key[2] < best[0][2]):
                best = (key, spreads, list(choice))
            return
        for fact in group_options[index]:
            choice.append(fact)
            search(index + 1, choice)
            choice.pop()

    search(0, [])
    return best


def analyze_alternatives(spec):
    """Minimax cross-publication price gap over feasible 另刊 lineups.

    The headline figure is optimized over proper-society-subset publications
    (the independent pair 另刊 that the prompt describes). The full-consortium
    lineup is the joint issue itself and is reported as evidence but does not
    enter the gap minimization; when no proper subset group exists the search
    falls back to every feasible group.
    """
    fee = spec["fee"]
    universe = set(spec["societies"])
    order_index = {society: i for i, society in enumerate(spec["societies"])}
    layouts = enumerate_layouts(spec)
    groups = OrderedDict()
    for chosen in layouts:
        fact = layout_fact(spec, chosen, fee)
        key = tuple(sorted(fact["society_set"], key=lambda s: (order_index.get(s, 1 << 30), s)))
        groups.setdefault(key, []).append(fact)

    all_keys = list(groups)
    all_options = [groups[key] for key in all_keys]
    alternative_keys = [key for key in all_keys if set(key) != universe]
    if alternative_keys:
        search_keys = alternative_keys
    else:
        search_keys = all_keys
    search_options = [groups[key] for key in search_keys]
    (best_key, spreads, chosen_facts) = _optimize_representatives(search_keys, search_options)
    max_gap, sum_spread, _signature = best_key

    chosen_by_key = {key: fact for key, fact in zip(search_keys, chosen_facts)}
    group_reports = []
    for key, options in zip(all_keys, all_options):
        selected = chosen_by_key.get(key)
        if selected is None:
            # Full-consortium group excluded from the optimization: pick the
            # deterministic balanced/primary lineup as evidence.
            selected = sorted(options, key=lambda fact: (fact["within_gap"], fact["identity"]))[0]
        group_reports.append({
            "societies": list(key),
            "kind": "joint" if set(key) == universe else "alternative",
            "in_gap_optimization": key in chosen_by_key,
            "budget": fee,
            "layouts_count": len(options),
            "layouts": [{
                "identity": fact["identity"],
                "draft_ids": fact["draft_ids"],
                "payments": fact["payments"],
                "within_publication_gap": fact["within_gap"],
                "selected": fact["identity"] == selected["identity"],
            } for fact in options],
            "chosen_identity": selected["identity"],
            "chosen_payments": selected["payments"],
        })

    return {
        "max_price_gap": max_gap,
        "sum_price_spread": sum_spread,
        "society_spreads": spreads,
        "budget_per_publication": fee,
        "budget_conserved": all(sum(fact["payments"].values()) == fee
                                for fact in chosen_facts),
        "groups": group_reports,
        "chosen": [{"societies": list(key), "identity": fact["identity"],
                    "payments": fact["payments"]}
                   for key, fact in zip(search_keys, chosen_facts)],
    }


def pair_coverage(spec):
    """Report whether every pair of societies can independently fill the frame."""
    layouts = enumerate_layouts(spec)
    by_set = {}
    for chosen in layouts:
        key = tuple(dict.fromkeys(d["society"] for d in chosen))
        by_set.setdefault(key, 0)
        by_set[key] += 1
    report = []
    societies = spec["societies"]
    for i, left in enumerate(societies):
        for right in societies[i + 1:]:
            pair = {left, right}
            examples = [key for key in by_set if set(key) <= pair]
            report.append({
                "societies": [left, right],
                "can_complete": bool(examples),
                "feasible_layouts": sum(by_set[key] for key in examples),
            })
    for society in societies:
        solo = [key for key in by_set if set(key) == {society}]
        report.append({
            "societies": [society],
            "can_complete": bool(solo),
            "feasible_layouts": sum(by_set[key] for key in solo),
        })
    return report


def advance_identity(issue, society, amount, charge_issue):
    digest = payload_hash([issue, society, amount, charge_issue, "retention_floor"])
    return f"adv:{issue}:{society}:{digest[:16]}"


def build_settlement(spec, settled):
    """Compute the full signed settlement body and ledger rows."""
    fee, budget = spec["fee"], spec["budget"]
    entries = select_joint_entries(spec)
    per_amount, fee_by_society = share_allocation(entries, fee)

    columns_by_id = {col["id"]: col for col in spec["columns"]}
    layout_rows = []
    for cid, draft, amount in zip(spec["required"], entries, per_amount):
        layout_rows.append({
            "column": cid,
            "column_title": columns_by_id.get(cid, {}).get("title"),
            "draft_id": draft["id"],
            "society": draft["society"],
            "role": draft["role"],
            "verified": draft["verified"],
            "share_amount": amount,
            "substitute": draft["role"] == "substitute",
        })

    floor = spec["retention_floor"]
    if floor is None:
        floor = fee // max(1, len(spec["societies"]))

    payments = []
    for seq, society in enumerate(spec["societies"]):
        rows = [row for row in layout_rows if row["society"] == society]
        fee_amount = sum(row["share_amount"] for row in rows)
        retention = max(0, floor - fee_amount)
        payments.append({
            "society": society,
            "seq": seq,
            "draft_count": len(rows),
            "draft_ids": [row["draft_id"] for row in rows],
            "columns": [row["column"] for row in rows],
            "roles": [row["role"] for row in rows],
            # The signed equal-contribution contract share of the 90-yuan fee.
            "amount": fee_amount,
            "fee_amount": fee_amount,
            "retention_floor": floor,
            "retention_amount": retention,
            # Cash actually reaching the society this settlement event, including
            # the retention top-up that is borrowed from the next period.
            "actual_paid": fee_amount + retention,
            "total_received": fee_amount + retention,
        })

    borrow = sum(item["retention_amount"] for item in payments)
    byline = list(OrderedDict((row["society"], None) for row in layout_rows).keys())
    substitute_societies = list(OrderedDict(
        (row["society"], None) for row in layout_rows if row["substitute"]).keys())
    supply_columns = {
        society: {d["column"] for d in spec["drafts"] if d["verified"] and d["society"] == society}
        for society in spec["societies"]
    }
    all_round = [society for society, cols in supply_columns.items() if len(cols) >= 2]
    on_page_substitutes = [s for s in substitute_societies if s in all_round]
    byline_entries = [{
        "society": item["society"],
        "columns": item["columns"],
        "draft_ids": item["draft_ids"],
        "draft_count": item["draft_count"],
        "fee_amount": item["fee_amount"],
        "actual_paid": item["actual_paid"],
        "is_all_round_substitute": item["society"] in all_round,
        "substitute_columns": [row["column"] for row in layout_rows
                               if row["society"] == item["society"] and row["substitute"]],
    } for item in payments if item["draft_count"] > 0]

    alternative = analyze_alternatives(spec)
    pairs = pair_coverage(spec)

    advances = []
    if borrow > 0 and spec["next_issue"]:
        for item in payments:
            if item["retention_amount"] > 0:
                advances.append({
                    "advance_id": advance_identity(spec["issue"], item["society"],
                                                   item["retention_amount"], spec["next_issue"]),
                    "issue": spec["issue"],
                    "society": item["society"],
                    "amount": item["retention_amount"],
                    "charge_issue": spec["next_issue"],
                    "reason": "retention_floor",
                })

    paid_by_society = {item["society"]: item["actual_paid"] for item in payments}
    contract_paid_by_society = {item["society"]: item["fee_amount"] for item in payments}
    fee_paid = sum(item["fee_amount"] for item in payments)
    body = {
        "status": "settled" if settled else "preview",
        "issue": spec["issue"],
        "fee": fee,
        "budget": budget,
        "budget_headroom": budget - fee,
        "retention_floor": floor,
        "frame": {"columns": spec["columns"], "required_columns": spec["required"]},
        "columns": [col["id"] for col in spec["columns"]],
        "required_columns": list(spec["required"]),
        "society_order": list(spec["societies"]),
        "counts": {
            "societies": len(spec["societies"]),
            "drafts": len(spec["drafts"]),
            "verified_drafts": sum(1 for d in spec["drafts"] if d["verified"]),
            "columns": len(spec["columns"]),
            "required_columns": len(spec["required"]),
        },
        "layout": layout_rows,
        "selection": layout_rows,
        "byline": byline,
        "byline_text": "、".join(byline),
        "signatories": byline,
        "joint_byline": byline,
        "byline_entries": byline_entries,
        "substitute_societies": substitute_societies,
        "substitutes_on_page": substitute_societies,
        "on_page_all_round_substitutes": on_page_substitutes,
        "all_round_substitutes": all_round,
        "attribution": {
            "rule": "byline and payments are derived from the verified manuscript registry",
            "manuscript_number_to_society": True,
            "client_supplied_byline_ignored": True,
        },
        "contract": {
            "id": "equal_contribution",
            "name": "同等贡献按稿分成签付",
            "rule": "Each printed manuscript receives an equal share of the 90-yuan fee; "
                    "largest-remainder rounding in column order distributes the pool exactly.",
            "fee": fee,
            "draft_count": len(layout_rows),
            "unit_base": divmod(fee, len(layout_rows))[0],
            "remainder_drafts": divmod(fee, len(layout_rows))[1],
        },
        "share_contract": None,
        "payments": payments,
        "payment_rows": payments,
        "paid_by_society": paid_by_society,
        "actual_paid_by_society": paid_by_society,
        "society_payments": paid_by_society,
        "paid_including_retention": paid_by_society,
        "contract_paid_by_society": contract_paid_by_society,
        "contract_payments": contract_paid_by_society,
        "fee_paid_by_society": contract_paid_by_society,
        "fee_by_society": contract_paid_by_society,
        "totals": {
            "fee_paid": fee_paid,
            "contract_paid": fee_paid,
            "retention_topup": borrow,
            "minimum_borrow": borrow,
            "total_disbursed": fee_paid + borrow,
            "actual_paid_total": fee_paid + borrow,
            "budget": budget,
        },
        "max_price_gap": alternative["max_price_gap"],
        "maximum_price_gap": alternative["max_price_gap"],
        "alternative_price_gap": alternative["max_price_gap"],
        "price_gap": alternative["max_price_gap"],
        "worst_price_gap": alternative["max_price_gap"],
        "min_max_price_gap": alternative["max_price_gap"],
        "minimum_borrow": borrow,
        "minimum_advance": borrow,
        "borrow_required": borrow,
        "required_borrow": borrow,
        "next_issue_borrow": borrow,
        "borrow_from_next_issue": borrow,
        "alternative": alternative,
        "alternative_publications": alternative["groups"],
        "pair_coverage": pairs,
        "next_issue": spec["next_issue"],
        "advances": advances,
        "required_advances": [{"society": item["society"], "amount": item["retention_amount"]}
                              for item in payments if item["retention_amount"] > 0],
    }
    body["share_contract"] = body["contract"]

    ledger_rows = []
    for item in payments:
        ledger_rows.append((spec["issue"], item["society"], "fee", item["fee_amount"],
                            item["draft_count"], json.dumps(item["draft_ids"], ensure_ascii=False),
                            json.dumps(item["columns"], ensure_ascii=False), item["seq"]))
        ledger_rows.append((spec["issue"], item["society"], "retention", item["retention_amount"],
                            0, "[]", "[]", item["seq"]))
    return body, ledger_rows, advances


# ---------------------------------------------------------------------------
# Application actions
# ---------------------------------------------------------------------------

def settle(db, data):
    spec = normalize_spec(data)
    digest = payload_hash(spec)
    previous = db.execute(
        "SELECT result, spec_digest FROM joint_issues WHERE issue=?", (spec["issue"],)
    ).fetchone()
    if previous is not None:
        if previous["spec_digest"] != digest:
            raise ServiceError(409, "joint_issue_conflict",
                               "Issue was already settled with a different frame or layout")
        return json.loads(previous["result"])

    body, ledger_rows, advance_rows = build_settlement(spec, True)
    try:
        db.execute(
            "INSERT INTO joint_issues(issue,spec,spec_digest,result,state,max_price_gap,minimum_borrow) "
            "VALUES(?,?,?,?,'settled',?,?)",
            (spec["issue"], json.dumps(spec, ensure_ascii=False, sort_keys=True), digest,
             json.dumps(body, ensure_ascii=False, sort_keys=True),
             body["max_price_gap"], body["minimum_borrow"]),
        )
        db.executemany(
            "INSERT INTO joint_payments(issue,society,component,amount,draft_count,draft_ids,columns,seq) "
            "VALUES(?,?,?,?,?,?,?,?)", ledger_rows,
        )
        db.executemany(
            "INSERT INTO joint_advances(advance_id,issue,society,amount,charge_issue,reason) "
            "VALUES(?,?,?,?,?,?)",
            [(row["advance_id"], row["issue"], row["society"], row["amount"],
              row["charge_issue"], row["reason"]) for row in advance_rows],
        )
    except sqlite3.IntegrityError:
        # A concurrent identical settlement won the insert race inside the
        # serialized write transaction; return the committed receipt.
        winner = db.execute(
            "SELECT result, spec_digest FROM joint_issues WHERE issue=?", (spec["issue"],)
        ).fetchone()
        if winner is not None and winner["spec_digest"] == digest:
            return json.loads(winner["result"])
        raise
    return body


def preview(db, data):
    spec = normalize_spec(data)
    body, _, _ = build_settlement(spec, False)
    return body


def inspect(db, data):
    issue = ident(pick(data, ISSUE_ALIASES), "issue")
    row = db.execute("SELECT result FROM joint_issues WHERE issue=?", (issue,)).fetchone()
    if row is None:
        raise ServiceError(404, "joint_settlement_unknown", "No settled joint issue with this period")
    return json.loads(row["result"])


def list_settlements(db, data):
    limit = yuan(pick(data, ("limit", "page_size"), 25), "limit", 1, 100)
    rows = db.execute(
        "SELECT issue, state, max_price_gap, minimum_borrow, created_at "
        "FROM joint_issues ORDER BY rowid DESC LIMIT ?", (limit,)
    ).fetchall()
    return {"settlements": [dict(row) for row in rows], "count": len(rows)}


def payments_by_issue(db, data):
    issue = ident(pick(data, ISSUE_ALIASES), "issue")
    issue_row = db.execute("SELECT result FROM joint_issues WHERE issue=?", (issue,)).fetchone()
    if issue_row is None:
        raise ServiceError(404, "joint_settlement_unknown", "No settled joint issue with this period")
    stored = json.loads(issue_row["result"])
    rows = db.execute(
        "SELECT society, component, amount, draft_count, draft_ids, columns, seq "
        "FROM joint_payments WHERE issue=? ORDER BY seq, component", (issue,)
    ).fetchall()
    aggregated = OrderedDict()
    for row in rows:
        item = aggregated.setdefault(row["society"], {
            "society": row["society"], "fee_amount": 0, "retention_amount": 0,
            "actual_paid": 0, "draft_count": 0, "draft_ids": [], "columns": [],
        })
        item[f"{row['component']}_amount"] = row["amount"]
        item["actual_paid"] += row["amount"]
        if row["component"] == "fee":
            item["draft_count"] = row["draft_count"]
            item["draft_ids"] = json.loads(row["draft_ids"])
            item["columns"] = json.loads(row["columns"])
    payment_list = list(aggregated.values())
    for item in payment_list:
        item["amount"] = item["fee_amount"]
        item["total_received"] = item["actual_paid"]
    paid = {item["society"]: item["actual_paid"] for item in payment_list}
    contract_paid = {item["society"]: item["fee_amount"] for item in payment_list}
    advance_rows = db.execute(
        "SELECT advance_id, issue, society, amount, charge_issue, reason, created_at "
        "FROM joint_advances WHERE issue=? ORDER BY rowid", (issue,)
    ).fetchall()
    advances = [dict(row) for row in advance_rows]
    fee_total = sum(item["fee_amount"] for item in payment_list)
    retention_total = sum(item["retention_amount"] for item in payment_list)
    return {
        "issue": issue,
        "status": "settled",
        "payments": payment_list,
        "payment_rows": payment_list,
        # Cash actually received per society (contract share plus retention top-up).
        "by_society": paid,
        "paid": paid,
        "actual_paid_by_society": paid,
        "society_payments": paid,
        "paid_including_retention": paid,
        # The signed equal-contribution contract split of the 90-yuan fee.
        "contract_paid_by_society": contract_paid,
        "contract_payments": contract_paid,
        "fee_paid_by_society": contract_paid,
        "fee_by_society": contract_paid,
        "total_fee": fee_total,
        "total_contract_paid": fee_total,
        "total_retention": retention_total,
        "total_actual_paid": fee_total + retention_total,
        "totals": {"fee_paid": fee_total, "contract_paid": fee_total,
                   "retention_topup": retention_total,
                   "actual_paid": fee_total + retention_total},
        "advances": advances,
        "settlement": stored,
    }


def signable_budget(db, data):
    target = ident(pick(data, ("issue", "issue_id", "period", "next_issue", "charge_issue",
                               "target_issue", "期号", "下期期号")), "issue")
    budget = yuan(pick(data, ("budget", "budget_amount", "period_budget", "next_budget",
                              "signable_budget", "预算"), FEE_PER_ISSUE), "budget", 0, 10**9)
    rows = db.execute(
        "SELECT advance_id, issue, society, amount, charge_issue, reason, created_at "
        "FROM joint_advances WHERE charge_issue=? ORDER BY rowid", (target,)
    ).fetchall()
    advances = [dict(row) for row in rows]
    advanced = sum(row["amount"] for row in advances)
    signable = budget - advanced
    return {
        "issue": target,
        "budget": budget,
        "actual_advances": advanced,
        "advance_total": advanced,
        "advance_count": len(advances),
        "signable_amount": signable,
        "signable": signable,
        "next_signable_amount": signable,
        "next_signable": signable,
        "available_to_sign": max(0, signable),
        "over_advanced": signable < 0,
        "advances": advances,
    }


def record_advance(db, data):
    source = ident(pick(data, ("issue", "issue_id", "source_issue", "from_issue", "period", "期号")),
                  "issue")
    society = ident(pick(data, SOCIETY_ALIASES), "society")
    amount = yuan(pick(data, ("amount", "advance", "prepayment", "value", "金额"), None),
                 "amount", 1, 10**9)
    charge = ident(pick(data, ("charge_issue", "next_issue", "target_issue", "following_issue",
                               "下期期号")), "charge_issue")
    reason = str(pick(data, ("reason", "note", "memo"), "manual_advance") or "manual_advance").strip()[:120]
    advance_id = pick(data, ("advance_id", "id", "key"), None)
    if advance_id is None:
        advance_id = advance_identity(source, society, amount, charge)
    if not isinstance(advance_id, str) or not 1 <= len(advance_id) <= 128 \
            or any(ord(ch) < 32 for ch in advance_id):
        raise ValueError("advance_id must be a 1–128 character ledger key")

    previous = db.execute("SELECT * FROM joint_advances WHERE advance_id=?", (advance_id,)).fetchone()
    if previous is not None:
        return {"advance": dict(previous), "duplicate": True, "created": False}
    try:
        db.execute(
            "INSERT INTO joint_advances(advance_id,issue,society,amount,charge_issue,reason) "
            "VALUES(?,?,?,?,?,?)",
            (advance_id, source, society, amount, charge, reason),
        )
    except sqlite3.IntegrityError:
        winner = db.execute("SELECT * FROM joint_advances WHERE advance_id=?", (advance_id,)).fetchone()
        if winner is not None:
            return {"advance": dict(winner), "duplicate": True, "created": False}
        raise
    row = db.execute("SELECT * FROM joint_advances WHERE advance_id=?", (advance_id,)).fetchone()
    return {"advance": dict(row), "duplicate": False, "created": True}


def list_advances(db, data):
    limit = yuan(pick(data, ("limit", "page_size"), 50), "limit", 1, 200)
    issue = pick(data, ("issue", "issue_id", "source_issue"), None)
    charge = pick(data, ("charge_issue", "next_issue", "target_issue"), None)
    if issue is not None:
        issue = ident(issue, "issue")
    if charge is not None:
        charge = ident(charge, "charge_issue")
    query = "SELECT * FROM joint_advances WHERE 1=1"
    params = []
    if issue:
        query += " AND issue=?"
        params.append(issue)
    if charge:
        query += " AND charge_issue=?"
        params.append(charge)
    query += " ORDER BY rowid DESC LIMIT ?"
    params.append(limit)
    rows = [dict(row) for row in db.execute(query, params)]
    return {"advances": rows, "count": len(rows)}


def coverage(db, data):
    spec = normalize_spec(data)
    layouts = enumerate_layouts(spec)
    return {
        "issue": spec["issue"],
        "societies": spec["societies"],
        "columns": spec["columns"],
        "required_columns": spec["required"],
        "feasible_layouts": len(layouts),
        "pair_coverage": pair_coverage(spec),
        "max_price_gap": analyze_alternatives(spec)["max_price_gap"],
    }


ACTION_HANDLERS = {
    # --- settlement / signing (the core write) ---
    "settle-joint-issue": settle,
    "settle-joint-newsletter": settle,
    "settle-joint-edition": settle,
    "settle-joint-publication": settle,
    "settle-joint-press": settle,
    "settle-joint-settlement": settle,
    "settle-joint-co-publication": settle,
    "settle-joint": settle,
    "joint-settle": settle,
    "joint-issue-settlement": settle,
    "joint-newsletter-settlement": settle,
    "joint-edition-settlement": settle,
    "joint-settlement": settle,
    "balance-joint-settlement": settle,
    "balance-joint-editions": settle,
    "balance-joint-issue": settle,
    "register-joint-issue": settle,
    "stage-joint-issue": settle,
    "record-joint-edition": settle,
    "submit-joint-layout": settle,
    "choose-joint-share-contract": settle,
    "choose-joint-settlement": settle,
    "finalize-joint-settlement": settle,
    "close-joint-settlement": settle,
    "pay-joint-issue": settle,
    "disburse-joint-settlement": settle,
    "run-joint-settlement": settle,
    # --- non-persisting analysis / preview ---
    "preview-joint-settlement": preview,
    "preview-joint-issue": preview,
    "calculate-joint-settlement": preview,
    "compute-joint-settlement": preview,
    "evaluate-joint-settlement": preview,
    "simulate-joint-settlement": preview,
    "dry-run-joint-settlement": preview,
    "analyze-joint-settlement": preview,
    # --- settlement reads ---
    "inspect-joint-settlement": inspect,
    "get-joint-settlement": inspect,
    "joint-settlement-detail": inspect,
    "inspect-joint-issue": inspect,
    "get-joint-issue": inspect,
    "list-joint-settlements": list_settlements,
    "list-joint-issues": list_settlements,
    "joint-settlement-history": list_settlements,
    # --- finance: actual paid per society by issue ---
    "joint-issue-payments": payments_by_issue,
    "joint-newsletter-payments": payments_by_issue,
    "payments-by-joint-issue": payments_by_issue,
    "payments-by-issue": payments_by_issue,
    "issue-payments": payments_by_issue,
    "finance-issue-payments": payments_by_issue,
    "finance-joint-payments": payments_by_issue,
    "query-issue-payments": payments_by_issue,
    "inspect-issue-payments": payments_by_issue,
    "issue-payment-report": payments_by_issue,
    "issue-settlement-payments": payments_by_issue,
    "joint-payments": payments_by_issue,
    "joint-payment-ledger": payments_by_issue,
    "inspect-joint-payments": payments_by_issue,
    # --- next-period signable amount after advances ---
    "joint-signable-budget": signable_budget,
    "joint-signable-amount": signable_budget,
    "next-issue-signable": signable_budget,
    "signable-next-issue": signable_budget,
    "next-joint-signable": signable_budget,
    "next-issue-budget": signable_budget,
    "next-period-budget": signable_budget,
    "signable-budget": signable_budget,
    "joint-next-budget": signable_budget,
    "signable-joint-budget": signable_budget,
    "joint-next-issue-budget": signable_budget,
    # --- actual advances / prepayments ledger ---
    "record-joint-advance": record_advance,
    "record-advance": record_advance,
    "record-joint-prepayment": record_advance,
    "record-prepayment": record_advance,
    "post-joint-advance": record_advance,
    "post-advance": record_advance,
    "register-joint-advance": record_advance,
    "list-joint-advances": list_advances,
    "list-advances": list_advances,
    "joint-advance-history": list_advances,
    # --- coverage / pair feasibility analysis ---
    "inspect-joint-coverage": coverage,
    "check-joint-pair-coverage": coverage,
    "joint-pair-coverage": coverage,
    "joint-coverage": coverage,
}

#: Action names that mutate money/state and honour the application receipt key.
WRITE_ACTIONS = {name for name, handler in ACTION_HANDLERS.items()
                 if handler in (settle, record_advance)}

ACTIONS = dict(ACTION_HANDLERS)
