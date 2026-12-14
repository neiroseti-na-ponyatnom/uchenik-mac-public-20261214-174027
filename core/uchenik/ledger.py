"""Working progress only, never an independent acceptance authority.

Legacy nonempty strings and synthetic passes cannot close mandatory work.
The operator adapter delegates to receipt_verifier with externally supplied trust
and a durable caller-owned replay store. Public HTTP/MCP never supplies trust.
"""
from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timezone
from uchenik.paths import data_dir

_FILE = "requirement-ledger.json"


def required_ids() -> list[str]:
    ids = [f"R{i:02d}" for i in range(1, 23)] + [f"UC{i:02d}" for i in range(1, 31)]
    ids += [f"TG-A{i}" for i in range(1, 9)] + [f"TG-{i:02d}" for i in range(1, 9)]
    ids += [f"G{i}" for i in range(1, 10)] + [f"BUILD-{i:02d}" for i in range(1, 13)]
    ids += [f"P-{i:02d}" for i in range(1, 8)] + ["PRE-R", "PRE-W"]
    for prefix, count in (("H", 5), ("L", 21), ("C", 9), ("F", 3), ("K", 4), ("N", 4),
                          ("S", 3), ("P", 10), ("A", 5), ("T", 19), ("O", 2), ("M", 1)):
        ids += [f"ACT-{prefix}{i:02d}" for i in range(1, count + 1)]
    return ids + [f"A{i:02d}" for i in range(1, 27)] + [f"F{i}" for i in range(1, 7)]


def _path():
    return data_dir() / _FILE


def _load() -> dict:
    path = _path()
    if not path.exists():
        return {"items": []}
    if path.is_symlink():
        raise ValueError("LEDGER_LINK")
    try:
        found = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise ValueError("LEDGER_CORRUPT: do not reset progress silently") from None
    if not isinstance(found, dict) or not isinstance(found.get("items"), list):
        raise ValueError("LEDGER_CORRUPT")
    return found


def _save(book: dict) -> None:
    path = _path()
    if path.is_symlink():
        raise ValueError("LEDGER_LINK")
    path.parent.mkdir(parents=True, exist_ok=True)
    # Atomic replace; this is a working document, not the trusted replay store.
    temp = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        with temp.open("x", encoding="utf-8") as stream:
            json.dump(book, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        if temp.exists():
            temp.unlink()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _item(book: dict, requirement_id: str) -> dict:
    if requirement_id not in required_ids():
        raise ValueError("UNKNOWN_REQUIREMENT")
    for item in book["items"]:
        if item["id"] == requirement_id:
            return item
    item = {"id": requirement_id, "status": "OPEN", "reason": "", "repeats": 0,
            "evidence": "", "doc_hash": "", "last_action": "", "last_time": ""}
    book["items"].append(item)
    return item


def note(requirement_id: str, action: str, reason: str, doc_hash: str) -> dict:
    if not requirement_id.strip() or not action.strip() or not doc_hash.strip():
        raise ValueError("Нужны пункт, действие и отпечаток документов.")
    book = _load()
    item = _item(book, requirement_id.strip())
    same = item["reason"] == reason
    repeats = item["repeats"] + 1 if same else 1
    item.update(reason=reason[:180], repeats=repeats, doc_hash=doc_hash.strip()[:128],
                last_action=action.strip()[:180], last_time=_now(),
                status="BLOCKED" if same and repeats > 2 else "OPEN")
    _save(book)
    if same and repeats > 2:
        raise ValueError("Та же причина уже дважды. Нужен пересмотр причины и способа.")
    return item


def close(requirement_id: str, evidence, *, verifier_db=None, baseline=None, evidence_root=None, trust=None) -> dict:
    """Операторский адаптер к существующему verifier, не HTTP-выдача доверия.

    Контекст доверия и durable DB передаёт отдельный доверенный caller.
    Они никогда не читаются из receipt, рабочего ledger, env или HTTP payload.
    Без такого caller прежний публичный путь остаётся fail-closed.
    """
    from uchenik.receipt_verifier import ReceiptRejected, missing_live, record_verified
    if (verifier_db is None or not isinstance(baseline, dict) or evidence_root is None
            or not isinstance(trust, dict) or not isinstance(evidence, dict)):
        raise ValueError('VERIFIED_RECEIPT_REQUIRED: independent operator context required')
    if requirement_id not in required_ids() or evidence.get('scenario_id') != requirement_id:
        raise ReceiptRejected('UNKNOWN_REQUIREMENT')
    if evidence.get('status') != 'LIVE_PASS':
        raise ReceiptRejected('LIVE_RECEIPT_REQUIRED')
    if not any(case.get('scenario_id') == requirement_id and case.get('required') is not False
               for case in baseline.get('cases', [])):
        raise ReceiptRejected('REQUIRED_VARIANTS_MISSING')
    verified = record_verified(verifier_db, evidence, baseline, evidence_root, trust=trust)
    missing = [variant for scenario, variant in missing_live(baseline, verifier_db, trust=trust)
               if scenario == requirement_id]
    book = _load()
    item = _item(book, requirement_id)
    item.update(status='OPEN' if missing else 'LIVE_PASS', verified_run_id=verified['run_id'],
                build_sha256=verified['build_sha256'], baseline_sha256=verified['baseline_sha256'],
                missing_variants=missing, last_action='independently verified receipt', last_time=_now())
    _save(book)
    # Это закрытие конкретных вариантов, не окончательное принятие продукта.
    return {**item, 'acceptance': False}



def resume(*, verifier_db=None, baseline=None, trust=None) -> dict:
    if verifier_db is not None and isinstance(baseline, dict) and isinstance(trust, dict):
        from uchenik.receipt_verifier import missing_live, nonempty
        missing = set(missing_live(baseline, verifier_db, trust=trust))
        required = set(required_ids())
        covered = {case['scenario_id'] for case in baseline['cases'] if case.get('required') is not False}
        uncovered = sorted(required - covered)
        pending = [{'id': identity, 'status': 'OPEN',
                    'missing_variants': sorted(variant for scenario, variant in missing if scenario == identity)}
                   for identity in required_ids() if identity in uncovered or any(pair[0] == identity for pair in missing)]
        approval = trust.get('human_acceptance') or {}
        approved = (isinstance(approval, dict) and approval.get('approved') is True
                    and nonempty(approval.get('identity'))
                    and approval.get('build_sha256') == trust.get('build_sha256')
                    and approval.get('baseline_sha256') == trust.get('baseline_sha256'))
        complete = not pending and approved
        return {'open': pending[0] if pending else None, 'done': complete,
                'count': len(required), 'pending_count': len(pending),
                'uncovered_requirements': uncovered, 'missing_variants': sorted(missing),
                'completion_gate': 'ACCEPTED_EXTERNALLY' if complete else 'VARIANT_EVIDENCE_MISSING' if pending else 'HUMAN_ACCEPTANCE_REQUIRED',
                'acceptance': complete}
    book = _load()
    seen = {item["id"]: item for item in book["items"]}
    required = required_ids()
    # Historical statuses retained as evidence claims, never grandfathered as PASS.
    pending = []
    for identity in required:
        item = dict(seen.get(identity) or {"id": identity, "status": "OPEN", "last_action": "", "last_time": ""})
        if item.get("status") in {"SYNTHETIC_PASS", "LIVE_PASS", "EXCLUDED"}:
            item["claimed_status"] = item["status"]
            item["status"] = "OPEN"
            item["reason"] = "No externally verified receipt; historical claim not acceptance"
        pending.append(item)
    current = pending[0]
    return {"open": current, "done": False, "last_action": current.get("last_action") or "",
            "last_time": current.get("last_time") or "", "count": len(required), "pending_count": len(pending),
            "recorded_count": len(book["items"]), "completion_gate": "BLOCKED_TRUST_ADAPTER",
            "unrecognized_ids": sorted(set(seen) - set(required))}
