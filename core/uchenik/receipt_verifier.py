"""F1 pure semantic verification, not independent acceptance.

Trust is supplied by an operator-owned caller outside author control. Never read
trust from receipt/workspace/env. The explicit operator CLI is in accept-installed;
public product HTTP/MCP endpoints cannot supply this context.
Commands are inspected as data, never executed. SQLite replay state must be
operator-owned and durable. Hashes alone do not prove content or independence.
"""
from __future__ import annotations
import hashlib
import json
import math
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath


class ReceiptRejected(ValueError):
    pass


def need(condition, code):
    if not condition:
        raise ReceiptRejected(code)


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
        separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def nonempty(value):
    return isinstance(value, str) and value.strip().lower() not in {"", "tbd", "unknown", "self", "unassigned"}


def sha(value):
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value) is not None


def stamp(value):
    need(isinstance(value, str), "TIME_TYPE")
    try:
        found = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise ReceiptRejected("TIME_FORMAT") from None
    need(found.tzinfo is not None and found.utcoffset().total_seconds() == 0, "TIME_UTC")
    return found


def artifact(root, item):
    need(isinstance(item, dict), "ARTIFACT_TYPE")
    ref = item.get("ref")
    need(nonempty(ref) and "\\" not in ref and ":" not in ref, "ARTIFACT_REF")
    path = PurePosixPath(ref)
    need(not path.is_absolute() and all(p not in {".", ".."} for p in path.parts), "ARTIFACT_ESCAPE")
    root = Path(root).resolve(strict=True)
    target = root
    for part in path.parts:
        target = target / part
        need(not target.is_symlink() and not getattr(target, "is_junction", lambda: False)(), "ARTIFACT_LINK")
    try:
        target.resolve(strict=True).relative_to(root)
        need(target.is_file(), "ARTIFACT_MISSING")
        payload = target.read_bytes()
    except (OSError, ValueError):
        raise ReceiptRejected("ARTIFACT_MISSING_OR_ESCAPE") from None
    need(sha(item.get("sha256")) and hashlib.sha256(payload).hexdigest() == item["sha256"], "ARTIFACT_HASH")
    return payload


def pinned_cases(baseline, trust):
    need(isinstance(baseline, dict) and isinstance(trust, dict), "EXTERNAL_TRUST_REQUIRED")
    need(digest(baseline) == trust.get("baseline_sha256"), "BASELINE_PIN")
    need(sha(baseline.get("criteria_sha256")), "CRITERIA_PIN")
    cases = baseline.get("cases")
    need(isinstance(cases, list) and bool(cases), "CASES_REQUIRED")
    need(all(isinstance(c, dict) and nonempty(c.get("scenario_id")) and nonempty(c.get("variant_id")) for c in cases), "CASE_ID")
    pairs = [(c["scenario_id"], c["variant_id"]) for c in cases]
    need(len(pairs) == len(set(pairs)), "BASELINE_DUPLICATE")
    return cases, pairs


def verify(receipt, baseline, evidence_root, *, trust=None):
    need(isinstance(receipt, dict), "OBJECT_REQUIRED")
    cases, pairs = pinned_cases(baseline, trust)
    need(receipt.get("criteria_sha256") == baseline["criteria_sha256"], "CRITERIA_MISMATCH")
    need(sha(trust.get("build_sha256")) and receipt.get("build_sha256") == trust["build_sha256"], "BUILD_MISMATCH")
    pair = (receipt.get("scenario_id"), receipt.get("variant_id"))
    need(pair in pairs, "UNKNOWN_SCENARIO_VARIANT")
    case = cases[pairs.index(pair)]
    need(nonempty(receipt.get("run_id")), "RUN_ID")
    need(nonempty(receipt.get("expected")) and nonempty(receipt.get("observed")), "EMPTY_RESULT")
    need(receipt["expected"] == case.get("expected"), "EXPECTED_CHANGED")
    start, end = stamp(receipt.get("started_utc")), stamp(receipt.get("ended_utc"))
    need(stamp(baseline.get("frozen_utc")) <= start <= end <= datetime.now(timezone.utc), "TIME_ORDER")
    mode, status = receipt.get("mode"), receipt.get("status")
    need(mode in {"static", "synthetic", "live"}, "MODE")
    need(status in {"OPEN", "IMPLEMENTED", "SYNTHETIC_PASS", "LIVE_PASS", "BLOCKED", "FAIL"}, "STATUS")
    need(status != "LIVE_PASS" or mode == "live", "SYNTHETIC_IS_NOT_LIVE")
    need(status != "SYNTHETIC_PASS" or mode == "synthetic", "PASS_MODE")
    env = receipt.get("environment")
    need(isinstance(env, dict) and env == case.get("environment"), "ENVIRONMENT_MISMATCH")
    need(all(nonempty(env.get(k)) for k in ("os", "arch", "client")), "ENVIRONMENT_EMPTY")
    versions = env.get("versions")
    need(isinstance(versions, dict) and bool(versions) and all(nonempty(k) and nonempty(v) for k, v in versions.items()), "VERSIONS_REQUIRED")
    items = receipt.get("artifacts")
    need(isinstance(items, list) and bool(items) and all(isinstance(i, dict) for i in items), "ARTIFACTS_REQUIRED")
    refs = [i.get("ref") for i in items]
    need(all(isinstance(r, str) for r in refs) and len(refs) == len(set(refs)), "ARTIFACT_DUPLICATE")
    for item in items:
        artifact(evidence_root, item)
    receipt_hash = digest(receipt)
    execution = trust.get("executions", {}).get(receipt["run_id"])
    need(isinstance(execution, dict) and execution.get("receipt_sha256") == receipt_hash, "EXECUTION_ATTESTATION")
    need(execution.get("mode") == mode, "EXECUTION_MODE")
    commands = receipt.get("commands")
    need(isinstance(commands, list), "COMMANDS_TYPE")
    if commands:
        need(commands == execution.get("commands"), "COMMAND_ATTESTATION")
        for command in commands:
            need(isinstance(command, dict) and nonempty(command.get("command")), "COMMAND_EMPTY")
            need(type(command.get("exit_code")) is int, "EXIT_UNKNOWN")
            need(status not in {"SYNTHETIC_PASS", "LIVE_PASS"} or command["exit_code"] == 0, "EXIT_FAILED")
    else:
        need(nonempty(receipt.get("manual_test")) and receipt["manual_test"] == execution.get("manual_test"), "MANUAL_ATTESTATION")
    rights, effects = receipt.get("rights_refs"), receipt.get("effects")
    need(isinstance(rights, list) and bool(rights) and all(nonempty(r) for r in rights) and len(rights) == len(set(rights)), "RIGHTS_REQUIRED")
    need(isinstance(effects, list) and bool(effects) and all(nonempty(e) for e in effects), "EFFECTS_REQUIRED")
    need(effects == execution.get("effects"), "EFFECT_ATTESTATION")
    permitted = set()
    for ref in rights:
        grant = trust.get("rights", {}).get(ref)
        need(isinstance(grant, dict) and grant.get("revoked") is False, "RIGHTS_UNTRUSTED")
        need(grant.get("run_id") == receipt["run_id"] and grant.get("build_sha256") == receipt["build_sha256"], "RIGHTS_SCOPE")
        need(stamp(grant.get("starts_utc")) <= start and end <= stamp(grant.get("expires_utc")), "RIGHTS_TIME")
        permitted.update(grant.get("effects", []))
    need(set(effects) <= permitted, "EFFECT_NOT_PERMITTED")
    usage = receipt.get("usage")
    need(isinstance(usage, dict), "USAGE_REQUIRED")
    usage_ref = usage.get("ref")
    fact = trust.get("usage", {}).get(usage_ref) if isinstance(usage_ref, str) else None
    need(isinstance(fact, dict) and fact.get("run_id") == receipt["run_id"] and fact.get("usage") == usage, "USAGE_ATTESTATION")
    need(usage.get("status") in {"none", "confirmed", "estimated", "unknown"}, "USAGE_STATUS")
    need(usage["status"] != "unknown" or status not in {"LIVE_PASS", "SYNTHETIC_PASS"}, "UNKNOWN_USAGE")
    amount = usage.get("amount")
    need(amount is None or (type(amount) in {int, float} and math.isfinite(amount) and amount >= 0), "USAGE_AMOUNT")
    for counter in ("model_calls", "paid_starts"):
        need(type(execution.get(counter)) is int and execution[counter] >= 0, "USAGE_COUNTER")
    need(type(execution.get("unknown_outcome")) is bool, "OUTCOME_UNKNOWN")
    if usage["status"] == "none":
        need(type(amount) in {int, float} and amount == 0 and execution["model_calls"] == 0 and execution["paid_starts"] == 0, "FALSE_ZERO_USAGE")
    elif usage["status"] in {"confirmed", "estimated"}:
        need(amount is not None and nonempty(usage.get("currency")), "USAGE_CURRENCY")
    else:
        need(amount is None, "UNKNOWN_IS_NOT_ZERO")
    need(not execution["unknown_outcome"] or status not in {"LIVE_PASS", "SYNTHETIC_PASS"}, "UNKNOWN_OUTCOME")
    if execution["model_calls"] or execution["paid_starts"]:
        need(execution.get("financial_reservation_verified") is True, "FINANCIAL_RESERVATION")
    if status == "LIVE_PASS":
        identity = receipt.get("reviewer")
        reviewer = trust.get("reviewers", {}).get(identity) if isinstance(identity, str) else None
        need(nonempty(identity) and isinstance(reviewer, dict), "REVIEWER_UNTRUSTED")
        need(nonempty(execution.get("author_identity")) and reviewer.get("independent") is True and identity != execution["author_identity"], "REVIEWER_NOT_INDEPENDENT")
        need(execution.get("reviewer_identity") == identity and execution.get("content_verified") is True, "REVIEW_NOT_ATTESTED")
    return {"run_id": receipt["run_id"], "scenario_id": pair[0], "variant_id": pair[1], "status": status,
            "receipt_sha256": receipt_hash, "build_sha256": trust["build_sha256"],
            "baseline_sha256": trust["baseline_sha256"], "acceptance": False}


def record_verified(db, receipt, baseline, root, *, trust=None):
    result = verify(receipt, baseline, root, trust=trust)
    db.execute("CREATE TABLE IF NOT EXISTS verified_receipts_v2(run_id TEXT PRIMARY KEY, scenario TEXT NOT NULL, variant TEXT NOT NULL, digest TEXT NOT NULL, status TEXT NOT NULL, build TEXT NOT NULL, baseline TEXT NOT NULL)")
    try:
        with db:
            db.execute("INSERT INTO verified_receipts_v2 VALUES (?,?,?,?,?,?,?)", tuple(result[k] for k in
                ("run_id", "scenario_id", "variant_id", "receipt_sha256", "status", "build_sha256", "baseline_sha256")))
    except sqlite3.IntegrityError:
        raise ReceiptRejected("RUN_ID_REPLAY") from None
    return result


def missing_live(baseline, db, *, trust=None):
    # Without external trust, everything remains missing. Historical receipts
    # from a different build/baseline must not satisfy this build's completeness.
    if trust is None:
        return [(c["scenario_id"], c["variant_id"]) for c in baseline["cases"] if c.get("required") is not False]
    cases, _ = pinned_cases(baseline, trust)
    need(sha(trust.get("build_sha256")), "BUILD_MISMATCH")
    try:
        present = set(db.execute("SELECT scenario,variant FROM verified_receipts_v2 WHERE status='LIVE_PASS' AND build=? AND baseline=?",
                                (trust["build_sha256"], trust["baseline_sha256"])))
    except sqlite3.OperationalError:
        present = set()
    return [(c["scenario_id"], c["variant_id"]) for c in cases if c.get("required") is not False and (c["scenario_id"], c["variant_id"]) not in present]
