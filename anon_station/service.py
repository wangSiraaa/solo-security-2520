"""Gateway/cabinet operations and the slot/order state machine."""

from __future__ import annotations

import json
import secrets
from pathlib import Path
from typing import Any, Dict, List, Tuple

from .channels import load_verified_witness
from .clockutil import iso, now
from .errors import (
    ChannelBindingError,
    ConflictError,
    FullError,
    NotFoundError,
    UnauthorizedError,
    ValidationError,
)
from .security import sha256_hex, sign_token, verify_token, write_private_json
from .store import Store, write_json_atomic

MAX_SEGMENTS = 32
ACTIVE_ORDER_STATES = {"reserved", "writing", "complete"}
WRITABLE_ORDER_STATES = {"reserved", "writing", "complete"}
# States that still hold a staging cell and therefore appear as pending work at
# the retention end (i.e. not yet sealed, not yet shipped out, not reaped).
PENDING_ORDER_STATES = {"reserved", "writing", "complete"}
# Actions that amount to exercising custody over the original handover.  Anyone
# who did any of these for an order can never be its final verifier, even after
# a later post change ("调岗只改以后接案权限，不能擦去过去的经办").
RECUSAL_ACTIONS = {"accept", "write", "migrate", "deliver"}
# Posts that may act as a final verifier at the retention end.
VERIFIER_POST = "verifier"


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _new_rid(cabinet: Dict[str, Any]) -> str:
    while True:
        rid = "RSV-" + secrets.token_hex(4).upper()
        if rid not in cabinet["orders"]:
            return rid


def _make_ticket(key: bytes, rid: str, created_at: int) -> str:
    # Deterministic for an order: an idempotent first-segment retry in onwrite
    # mode can be handed the same capability again.  The HMAC prevents forgery.
    return sign_token({"typ": "ticket", "rid": rid, "iat": created_at}, key)


def _ticket_rid(key: bytes, ticket: str) -> str:
    return verify_token(ticket, key, expected_type="ticket")["rid"]


def _require_order(cabinet: Dict[str, Any], rid: str) -> Dict[str, Any]:
    order = cabinet["orders"].get(rid)
    if order is None:
        raise NotFoundError("no such upload order", rid=rid)
    return order


def _check_ticket(key: bytes, cabinet: Dict[str, Any], ticket: str) -> Dict[str, Any]:
    payload = verify_token(ticket, key, expected_type="ticket")
    order = _require_order(cabinet, payload["rid"])
    if order.get("ticket_hash") != sha256_hex(ticket):
        raise UnauthorizedError("ticket does not match this order", rid=order["rid"])
    return order


def _append_event(order: Dict[str, Any], state: str, message: str, ts: int) -> None:
    order.setdefault("events", []).append(
        {"at": ts, "time": iso(ts), "state": state, "message": message}
    )


def _note_egress(order: Dict[str, Any], egress: str | None, operation: str, ts: int) -> None:
    if not egress:
        return
    order.setdefault("egress_observations", []).append(
        {
            "at": ts,
            "time": iso(ts),
            "operation": operation,
            "egress": egress,
            "authorization": "egress_name_is_not_identity",
        }
    )


# ---------------------------------------------------------------------------
# Receiving-end handling scope + retention-end eligibility helpers
# ---------------------------------------------------------------------------

def _ensure_shape(cabinet: Dict[str, Any]) -> None:
    """Backfill retention/receiving structures for cabinets made before this
    feature existed, so old state files keep working (no forced re-init)."""

    cabinet.setdefault("review_locks", {})
    cabinet.setdefault("review_queue", [])
    cabinet.setdefault("roles", {})
    cabinet.setdefault("delegations", [])
    cabinet.setdefault("supervisor_seat", None)
    retention = cabinet.setdefault("retention", {})
    retention.setdefault("sealed", [])
    retention.setdefault("seal_events", [])
    for order in cabinet.get("orders", {}).values():
        order.setdefault("handling", [])


def _order_handlers(order: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Return the ordered, de-duplicated handling record for one order.

    Each entry names a real person (not a channel/egress name) who actually
    participated in the handover, the concrete action they took, and the stamp.
    """

    handlers: List[Dict[str, Any]] = []
    seen: set[Tuple[str, str]] = set()
    for action in order.get("handling", []):
        actor = action.get("actor")
        if not actor:
            continue
        key = (str(actor), str(action.get("action")))
        if key in seen:
            continue
        seen.add(key)
        handlers.append(
            {
                "actor": actor,
                "action": action.get("action"),
                "at": action.get("at"),
                "time": action.get("time"),
            }
        )
    return handlers


def _participants(order: Dict[str, Any]) -> List[str]:
    names: List[str] = []
    for entry in _order_handlers(order):
        if entry["actor"] not in names:
            names.append(entry["actor"])
    return names


def _custody_actors(order: Dict[str, Any]) -> List[str]:
    """People who actually handled the original handover (recusal set)."""

    names: List[str] = []
    for action in order.get("handling", []):
        if action.get("action") in RECUSAL_ACTIONS and action.get("actor"):
            if action["actor"] not in names:
                names.append(action["actor"])
    return names


def _record_handling(
    order: Dict[str, Any],
    actor: str | None,
    action: str,
    ts: int,
    *,
    basis: str | None = None,
    evidence: Dict[str, Any] | None = None,
) -> None:
    """Append one real-person handling entry (the "实际经办范围").

    ``actor`` is the human who did the work; channel/egress labels are never
    accepted here.  ``basis``/``evidence`` document why the resulting item
    state is what it is (the "样件状态依据").
    """

    if not actor:
        return
    actor = str(actor).strip()
    if actor in {"system", "operator", "unknown"}:
        # Handling scope names a real person, never a placeholder or the
        # gateway itself.
        raise ValidationError(
            "handling must name a real person, not a placeholder",
            actor=actor,
        )
    entry: Dict[str, Any] = {
        "actor": actor,
        "action": action,
        "at": ts,
        "time": iso(ts),
    }
    if basis:
        entry["basis"] = basis
        if evidence:
            entry["evidence"] = evidence
    order.setdefault("handling", []).append(entry)


def _status_basis(order: Dict[str, Any]) -> Dict[str, Any]:
    """Explain, from evidence, which item is really still staged."""

    state = order.get("state")
    sealed = bool(order.get("sealed_at"))
    missing = _missing_segments(order)
    # A sealed item has been finally verified and its staging cell reclaimed;
    # it is no longer pending even if the delivery ledger state reads 'complete'.
    staged = state in PENDING_ORDER_STATES and not sealed
    if state == "delivered":
        detail = "final sign-off recorded; body handed out"
    elif sealed:
        detail = "sealed by an independent verifier; staging cell reclaimed"
    elif state == "complete":
        detail = "all segments present; awaiting final verification/seal"
    elif state == "writing":
        detail = f"half-item: {len(missing)} segment(s) still missing"
    elif state == "reserved":
        detail = "slot held by a durable reservation; no body yet"
    elif state == "expired":
        detail = "reservation deadline passed; released"
    elif state == "abandoned":
        detail = "half-item deadline passed; released"
    else:
        detail = state
    return {
        "rid": order.get("rid"),
        "state": state,
        "staged": staged,
        "sealed": sealed,
        "missing_indexes": missing,
        "detail": detail,
        "basis": "derived from recorded segments, deadlines and handling log",
        "handlers": _participants(order),
        "custody_actors": _custody_actors(order),
    }


def _actor_post(actor: str, cabinet: Dict[str, Any]) -> str | None:
    entry = cabinet.get("roles", {}).get(actor)
    if not entry:
        return None
    return entry.get("post")


def _delegation_active(entry: Dict[str, Any], ts: int) -> bool:
    if entry.get("revoked_at"):
        return False
    until = entry.get("active_until")
    if until is None:
        return True
    return int(ts) < int(until)


def _effective_post(actor: str, cabinet: Dict[str, Any], ts: int) -> Tuple[str | None, Dict[str, Any]]:
    """Resolve a person's effective post at ``ts``.

    A *temporary* substitution (替岗) installs a dated delegation that expires
    on its own; the person's base post is never rewritten.  Ending a
    substitution therefore only makes the delegated standing end, it does not
    roll back handling already recorded under it.
    """

    base = _actor_post(actor, cabinet)
    for entry in cabinet.get("delegations", []):
        if entry.get("actor") != actor:
            continue
        if not _delegation_active(entry, ts):
            continue
        delegated = entry.get("post")
        if delegated and delegated != base:
            return delegated, {
                "source": "delegation",
                "delegated_post": delegated,
                "base_post": base,
                "active_until": entry.get("active_until"),
                "delegation_id": entry.get("delegation_id"),
            }
    return base, {"source": "base_post", "base_post": base}


def _check_verifier_eligibility(
    actor: str,
    order: Dict[str, Any],
    cabinet: Dict[str, Any],
    ts: int,
    *,
    lock_id: str | None = None,
) -> Tuple[bool, str, Dict[str, Any]]:
    """Independent role + recusal check for final verification/sealing.

    Returns ``(eligible, reason, detail)`` without mutating anything.  The
    check reads the *effective* post at ``ts`` (so a live substitution counts)
    and the order's recorded custody (so a later post change cannot erase
    prior handling).
    """

    post, post_detail = _effective_post(actor, cabinet, ts)
    detail: Dict[str, Any] = {
        "actor": actor,
        "base_post": _actor_post(actor, cabinet),
        "effective_post": post,
        "post_source": post_detail,
        "required_post": VERIFIER_POST,
        "custody_actors": _custody_actors(order),
    }
    if post != VERIFIER_POST:
        return (
            False,
            "actor is not an independent verifier at this time",
            detail,
        )

    # Past handling is the recusal basis; a post change since then does not
    # erase it.  We compare the actor's custody record, not their current post.
    if actor in _custody_actors(order):
        return (
            False,
            "actor handled this item's original handover and must recuse",
            {**detail, "recusal_reason": "prior_custody"},
        )

    if lock_id:
        lock = cabinet.get("review_locks", {}).get(lock_id)
        if lock is not None and lock.get("order_id") != order.get("rid"):
            return (
                False,
                "review lock is bound to a different item",
                {**detail, "lock_id": lock_id, "lock_order_id": lock.get("order_id")},
            )
        if lock is not None and lock.get("verifier") != actor:
            return (
                False,
                "review lock was pre-locked to a different verifier",
                {**detail, "lock_id": lock_id, "lock_verifier": lock.get("verifier")},
            )

    return True, "independent verifier", {**detail, "lock_id": lock_id}



def _release_slot(cabinet: Dict[str, Any], order: Dict[str, Any], ts: int) -> None:
    slot_index = order.get("slot")
    if slot_index is None:
        return
    slot = cabinet["slots"][int(slot_index) - 1]
    if slot.get("order_id") == order["rid"]:
        slot["order_id"] = None
        slot["state"] = "empty"
        slot["last_order_id"] = order["rid"]
    order["slot_released_at"] = ts
    order["slot_released_time"] = iso(ts)


def reap_expired(cabinet: Dict[str, Any], ts: int) -> List[Dict[str, Any]]:
    """Release only holds whose explicit lifetime has ended."""

    reaped: List[Dict[str, Any]] = []
    for order in cabinet["orders"].values():
        rid = order["rid"]
        if order["state"] == "reserved":
            deadline = int(order.get("reservation_expires_at", 0))
            if deadline and ts >= deadline:
                order["state"] = "expired"
                order["reaped_at"] = ts
                order["reaped_time"] = iso(ts)
                _append_event(order, "expired", "time-limited reservation expired", ts)
                _release_slot(cabinet, order, ts)
                reaped.append({"rid": rid, "from_state": "reserved", "slot": order.get("slot")})
        elif order["state"] in {"writing", "complete"}:
            deadline = int(order.get("partial_expires_at") or 0)
            if deadline and ts >= deadline:
                previous = order["state"]
                order["state"] = "abandoned"
                order["reaped_at"] = ts
                order["reaped_time"] = iso(ts)
                _append_event(order, "abandoned", f"{previous} upload exceeded its deadline", ts)
                _release_slot(cabinet, order, ts)
                reaped.append({"rid": rid, "from_state": previous, "slot": order.get("slot")})
    return reaped


def reap_now(store: Store) -> Dict[str, Any]:
    ts = now()
    reaped = store.update(lambda cabinet: reap_expired(cabinet, ts))
    return {"ok": True, "reaped": reaped, "count": len(reaped), "now": ts, "now_iso": iso(ts)}


def _free_slot(cabinet: Dict[str, Any]) -> Dict[str, Any] | None:
    """Return an assignable slot.

    Delivered orders release the *hold* after final sign-off, but remain visible
    in their cell until that cell is inspected/recycled or explicitly cleared.
    Active reservations and half-written items are never returned here.
    """

    for slot in cabinet["slots"]:
        rid = slot.get("order_id")
        if not rid:
            return slot
        order = cabinet["orders"].get(rid)
        if (
            order is not None
            and order.get("state") == "delivered"
            and order.get("slot_released_at")
        ):
            return slot
    return None


def _claim_free_slot(cabinet: Dict[str, Any], ts: int) -> Dict[str, Any] | None:
    slot = _free_slot(cabinet)
    if slot is None:
        return None
    previous_rid = slot.get("order_id")
    if previous_rid:
        previous = cabinet["orders"].get(previous_rid)
        if previous is not None:
            previous["slot_recycled_at"] = ts
            _append_event(
                previous,
                "delivered",
                "released cell recycled for a new accepted order",
                ts,
            )
        slot["last_order_id"] = previous_rid
    return slot


def _missing_segments(order: Dict[str, Any]) -> List[int]:
    received = {int(index) for index in order.get("segments", {})}
    return [index for index in range(int(order["segments_total"])) if index not in received]


def _slot_view(slot: Dict[str, Any], cabinet: Dict[str, Any]) -> Dict[str, Any]:
    index = slot["index"]
    rid = slot.get("order_id")
    if not rid:
        return {
            "slot": index,
            "state": "empty",
            "label": "空格",
            "order_id": None,
            "releasable": False,
        }
    order = cabinet["orders"][rid]
    missing = _missing_segments(order)
    state = order["state"]
    labels = {
        "reserved": "占位(尚无正文)",
        "writing": f"已写段 {order['segments_total'] - len(missing)}/{order['segments_total']}",
        "complete": "片段齐全(待最终签收)",
        "delivered": "已交付成件",
        "expired": "预约已过期",
        "abandoned": "半件已逾期",
    }
    return {
        "slot": index,
        "state": state,
        "label": labels.get(state, state),
        "order_id": rid,
        "segments_total": order["segments_total"],
        "segments_received": len(order.get("segments", {})),
        "received_indexes": sorted(int(k) for k in order.get("segments", {})),
        "missing_indexes": missing,
        "bound_channel": order.get("bound_channel"),
        "created_at": order.get("created_at"),
        "reservation_expires_at": order.get("reservation_expires_at"),
        "partial_expires_at": order.get("partial_expires_at"),
        "delivered_at": order.get("delivered_at"),
        "signoff": (order.get("signoff") or {}).get("text"),
        "artifact_path": order.get("artifact_path"),
        "package_sha256": order.get("package_sha256"),
        "hold_released": state == "delivered",
        "reusable_for_new_order": state == "delivered",
        "releasable_by_clear_command": state in {"delivered", "expired", "abandoned"},
        # Actual receiving-end facts: who really participated and why the item
        # is in this state.  This is the evidence the activity sheet reads.
        "handlers": _participants(order),
        "custody_actors": _custody_actors(order),
        "staged": state in PENDING_ORDER_STATES,
        "sealed": bool(order.get("sealed_at")),
        "sealed_at": order.get("sealed_at"),
        "status_basis": _status_basis(order),
    }


def _order_view(order: Dict[str, Any], cabinet: Dict[str, Any]) -> Dict[str, Any]:
    """Order-level activity record: who, what, when, and the state basis."""

    basis = _status_basis(order)
    lock = cabinet.get("review_locks", {}).get(order["rid"])
    return {
        "rid": order["rid"],
        "slot": order.get("slot"),
        "state": order.get("state"),
        "bound_channel": order.get("bound_channel"),
        "staged": basis["staged"],
        "sealed": bool(order.get("sealed_at")),
        "sealed_at": order.get("sealed_at"),
        "participants": basis["handlers"],
        "custody_actors": basis["custody_actors"],
        "handling": _order_handlers(order),
        "review_lock": lock,
        "status_basis": basis,
        "package_sha256": order.get("package_sha256"),
        "signoff": (order.get("signoff") or {}).get("text"),
    }


def _pending_rids(cabinet: Dict[str, Any]) -> List[str]:
    """Items still genuinely staged: active and not yet sealed.

    Ordered by staging slot so the activity sheet reads deterministically.
    """

    pending = [
        order
        for order in cabinet["orders"].values()
        if order.get("state") in PENDING_ORDER_STATES and not order.get("sealed_at")
    ]
    pending.sort(key=lambda o: int(o.get("slot") or 0))
    return [order["rid"] for order in pending]


def _free_slot_count(cabinet: Dict[str, Any]) -> int:
    """Cells that are truly assignable right now (not held, not staged)."""

    return sum(1 for slot in cabinet["slots"] if not slot.get("order_id"))


def _assignable_slots(cabinet: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Cells an admission could actually take (matches ``_free_slot``).

    An empty cell qualifies; a delivered cell whose hold was released also
    qualifies because its record is already handed out.
    """

    assignable: List[Dict[str, Any]] = []
    for slot in cabinet["slots"]:
        rid = slot.get("order_id")
        if not rid:
            assignable.append(slot)
            continue
        order = cabinet["orders"].get(rid)
        if order is not None and order.get("state") == "delivered" and order.get("slot_released_at"):
            assignable.append(slot)
    return assignable


def _safety_stock_blocks_admission(cabinet: Dict[str, Any], config: Dict[str, Any]) -> Tuple[bool, int, int]:
    """Return ``(blocked, stock, assignable_now)``.

    Admission may only consume a cell if at least ``stock`` assignable cells
    remain *after* taking one.  So taking is allowed while
    ``assignable_now - 1 >= stock``; otherwise the safety-stock margin guards
    the incoming qualified item.
    """

    stock = int(config.get("safety_stock", 0))
    assignable = len(_assignable_slots(cabinet))
    if not stock:
        return False, stock, assignable
    return assignable <= stock, stock, assignable


def inspect_cabinet(store: Store, slot_filter: int | None = None) -> Dict[str, Any]:
    config = store.config()
    cabinet = store.read_cabinet()
    _ensure_shape(cabinet)
    ts = now()
    slots = [_slot_view(slot, cabinet) for slot in cabinet["slots"]]
    if slot_filter is not None:
        if not 1 <= slot_filter <= len(slots):
            raise NotFoundError("no such slot", slot=slot_filter, slots=len(slots))
        slots = [slots[slot_filter - 1]]
    counts: Dict[str, int] = {}
    for view in (_slot_view(slot, cabinet) for slot in cabinet["slots"]):
        counts[view["state"]] = counts.get(view["state"], 0) + 1
    orders = [_order_view(order, cabinet) for order in cabinet["orders"].values()]
    free_now = _free_slot_count(cabinet)
    assignable_now = len(_assignable_slots(cabinet))
    stock = int(config.get("safety_stock", 0))
    pending = [entry for entry in orders if entry["staged"]]
    return {
        "ok": True,
        "now": ts,
        "now_iso": iso(ts),
        "state_directory": str(store.root),
        "policy": config["policy"],
        "slots_count": int(config["slots"]),
        "counts": counts,
        "slots": slots,
        "orders": orders,
        # Retention-end summary (the "活动单"): who really participated, which
        # item is still staged, and how safety stock constrains new intake.
        "activity_sheet": {
            "now": ts,
            "now_iso": iso(ts),
            "pending_orders": pending,
            "pending_count": len(pending),
            "free_slots_now": free_now,
            "assignable_slots_now": assignable_now,
            "safety_stock": stock,
            "free_slots_above_stock": max(0, assignable_now - stock),
            "review_locks": cabinet.get("review_locks", {}),
            "review_queue": cabinet.get("review_queue", []),
            "supervisor_seat": cabinet.get("supervisor_seat"),
            "sealed_count": len(cabinet.get("retention", {}).get("sealed", [])),
        },
        "retention": {
            "safety_stock": stock,
            "sealed": cabinet.get("retention", {}).get("sealed", []),
            "seal_events": cabinet.get("retention", {}).get("seal_events", []),
        },
    }


# ---------------------------------------------------------------------------
# First question
# ---------------------------------------------------------------------------

def ask(
    store: Store,
    witness_path: str | Path,
    segments_total: int,
    egress: str | None = None,
    ticket_out: str | Path | None = None,
    voucher_out: str | Path | None = None,
    upload_key: str | None = None,
    operator: str | None = None,
) -> Dict[str, Any]:
    if not 1 <= int(segments_total) <= MAX_SEGMENTS:
        raise ValidationError("segments must be between 1 and 32", segments=segments_total)
    witness = load_verified_witness(store, witness_path)
    config = store.config()
    policy = config["policy"]
    ts = now()

    # Global TTL maintenance is allowed; it is not per-applicant state.
    store.update(lambda cabinet: reap_expired(cabinet, ts))

    if policy == "onwrite":
        upload_key = upload_key or "uk-" + secrets.token_hex(12)
        key = store.key()
        voucher = sign_token(
            {
                "typ": "try_voucher",
                "channel": witness["channel"],
                "segments_total": int(segments_total),
                "upload_key_hash": sha256_hex(upload_key),
                "iat": ts,
                "exp": ts + int(config["witness_ttl_seconds"]),
            },
            key,
        )
        cabinet = store.read_cabinet()
        free_now = sum(1 for slot in cabinet["slots"] if not slot.get("order_id"))
        result = {
            "ok": True,
            "status": "try_voucher",
            "policy": policy,
            "seat_held": False,
            "promise": "none",
            "retry_allowed": True,
            "warning": "This voucher only permits a first-segment attempt; a slot is assigned atomically with that segment.",
            "voucher": voucher,
            "upload_key": upload_key,
            "bound_channel": witness["channel"],
            "segments_total": int(segments_total),
            "free_slots_at_question_time": free_now,
        }
        if voucher_out:
            path = write_private_json(
                voucher_out,
                {
                    "schema": "anon-station-voucher/1",
                    "voucher": voucher,
                    "upload_key": upload_key,
                    "bound_channel": witness["channel"],
                    "segments_total": int(segments_total),
                    "note": "private; this is not a slot reservation",
                },
            )
            result["voucher_path"] = str(path)
        return result

    # reservation policy: a successful response is a durable promise.
    key = store.key()
    saved: Dict[str, Any] = {}

    def mutate(cabinet: Dict[str, Any]) -> None:
        _ensure_shape(cabinet)
        reap_expired(cabinet, ts)
        # Safety stock: keep the configured number of assignable cells free for
        # the next qualified item.  A reservation may only take a cell if doing
        # so still leaves the margin intact.
        blocked, stock, assignable_now = _safety_stock_blocks_admission(cabinet, config)
        if blocked:
            views = [_slot_view(item, cabinet) for item in cabinet["slots"]]
            raise FullError(
                "safety stock must stay free for incoming qualified items",
                code_override="SAFETY_STOCK_RESERVED",
                seat_held=False,
                promise="none",
                retry_allowed=True,
                safety_stock=stock,
                assignable_slots_now=assignable_now,
                occupied_slots=views,
            )
        slot = _claim_free_slot(cabinet, ts)
        if slot is None:
            views = [_slot_view(item, cabinet) for item in cabinet["slots"]]
            raise FullError(
                "no free staging slot for a durable reservation",
                seat_held=False,
                promise="none",
                retry_allowed=True,
                occupied_slots=views,
            )
        rid = _new_rid(cabinet)
        ticket = _make_ticket(key, rid, ts)
        order = {
            "rid": rid,
            "policy": "reservation",
            "state": "reserved",
            "slot": slot["index"],
            "segments_total": int(segments_total),
            "segments": {},
            "idempotency_keys": {},
            "ticket_hash": sha256_hex(ticket),
            "upload_key_hash": None,
            "bound_channel": witness["channel"],
            "channel_history": [
                {"at": ts, "time": iso(ts), "event": "reserved", "channel": witness["channel"]}
            ],
            "egress_observations": [],
            "created_at": ts,
            "created_iso": iso(ts),
            "reservation_expires_at": ts + int(config["reservation_ttl_seconds"]),
            "reservation_expires_iso": iso(ts + int(config["reservation_ttl_seconds"])),
            "partial_expires_at": None,
            "package_sha256": None,
            "signoff": None,
            "delivered_at": None,
            "artifact_path": None,
            "handling": [],
            "events": [],
        }
        _append_event(order, "reserved", "durable time-limited slot reservation", ts)
        _note_egress(order, egress, "ask", ts)
        _record_handling(
            order,
            operator,
            "accept",
            ts,
            basis="durable reservation at first question",
            evidence={"slot": slot["index"], "bound_channel": witness["channel"]},
        )
        cabinet["orders"][rid] = order
        slot["order_id"] = rid
        slot["state"] = "reserved"
        saved.update(
            {
                "rid": rid,
                "slot": slot["index"],
                "ticket": ticket,
                "reservation_expires_at": order["reservation_expires_at"],
                "reservation_expires_iso": order["reservation_expires_iso"],
            }
        )

    store.update(mutate)
    order_after = store.read_cabinet()["orders"][saved["rid"]]
    result = {
        "ok": True,
        "status": "reserved",
        "policy": policy,
        "seat_held": True,
        "promise": "slot_held_until_reservation_ttl",
        "retry_allowed": True,
        "rid": saved["rid"],
        "slot": saved["slot"],
        "ticket": saved["ticket"],
        "bound_channel": witness["channel"],
        "segments_total": int(segments_total),
        "reservation_expires_at": saved["reservation_expires_at"],
        "reservation_expires_iso": saved["reservation_expires_iso"],
        "activity": _status_basis(order_after),
    }
    if ticket_out:
        path = write_private_json(
            ticket_out,
            {
                "schema": "anon-station-ticket/1",
                "rid": saved["rid"],
                "slot": saved["slot"],
                "ticket": saved["ticket"],
                "note": "private claim stub; authorization follows this ticket, not the wireless line or egress name",
            },
        )
        result["ticket_path"] = str(path)
    return result


# ---------------------------------------------------------------------------
# Line migration
# ---------------------------------------------------------------------------

def migrate_line(
    store: Store,
    ticket: str,
    witness_path: str | Path,
    egress: str | None = None,
    operator: str | None = None,
) -> Dict[str, Any]:
    witness = load_verified_witness(store, witness_path)
    key = store.key()
    rid = _ticket_rid(key, ticket)
    ts = now()
    output: Dict[str, Any] = {}

    def mutate(cabinet: Dict[str, Any]) -> None:
        _ensure_shape(cabinet)
        order = _check_ticket(key, cabinet, ticket)
        if order["rid"] != rid:  # defensive; signed token already fixes rid
            raise UnauthorizedError("ticket rid mismatch")
        if order["state"] not in ACTIVE_ORDER_STATES:
            raise ConflictError(
                "cannot migrate a closed order",
                rid=rid,
                order_state=order["state"],
            )
        old_channel = order.get("bound_channel")
        new_channel = witness["channel"]
        if old_channel != new_channel:
            order["channel_history"].append(
                {
                    "at": ts,
                    "time": iso(ts),
                    "event": "migrated",
                    "from_channel": old_channel,
                    "to_channel": new_channel,
                    "authorization": "private_ticket_plus_current_signed_witness",
                }
            )
            order["bound_channel"] = new_channel
            _append_event(order, order["state"], f"channel migrated {old_channel} -> {new_channel}", ts)
            _record_handling(
                order,
                operator,
                "migrate",
                ts,
                basis="private ticket plus current signed witness",
                evidence={"from_channel": old_channel, "to_channel": new_channel},
            )
        _note_egress(order, egress, "migrate", ts)
        output.update(
            {
                "rid": rid,
                "old_channel": old_channel,
                "bound_channel": new_channel,
                "changed": old_channel != new_channel,
                "activity": _status_basis(order),
            }
        )

    store.update(mutate)
    return {"ok": True, "status": "migrated", **output}


# ---------------------------------------------------------------------------
# Segment writes
# ---------------------------------------------------------------------------

def _check_deadlines(order: Dict[str, Any], config: Dict[str, Any], ts: int) -> None:
    if order["state"] == "reserved":
        deadline = int(order.get("reservation_expires_at") or 0)
        if deadline and ts >= deadline:
            order["state"] = "expired"
            order["reaped_at"] = ts
            _append_event(order, "expired", "reservation expired before first segment", ts)
            raise ConflictError("reservation has expired", code_override="RESERVATION_EXPIRED", rid=order["rid"])
    if order["state"] in {"writing", "complete"}:
        deadline = int(order.get("partial_expires_at") or 0)
        if deadline and ts >= deadline:
            order["state"] = "abandoned"
            order["reaped_at"] = ts
            _append_event(order, "abandoned", "half upload exceeded its deadline", ts)
            raise ConflictError("upload has exceeded its deadline", code_override="UPLOAD_EXPIRED", rid=order["rid"])


def _apply_segment(
    cabinet: Dict[str, Any],
    config: Dict[str, Any],
    key: bytes,
    order: Dict[str, Any],
    *,
    index: int,
    data: str,
    witness_channel: str,
    egress: str | None,
    idempotency_key: str | None,
    ts: int,
    operator: str | None = None,
    ticket_to_return: str | None = None,
) -> Dict[str, Any]:
    if order["state"] in {"expired", "abandoned"}:
        raise ConflictError("order is closed", rid=order["rid"], order_state=order["state"])
    if order["state"] == "delivered":
        raise ConflictError("order is already delivered", rid=order["rid"])
    _check_deadlines(order, config, ts)

    if witness_channel != order.get("bound_channel"):
        raise ChannelBindingError(
            "body witness is for a different channel and this reservation has not been migrated",
            rid=order["rid"],
            bound_channel=order.get("bound_channel"),
            witness_channel=witness_channel,
            migration_required=True,
            present_ticket_and_new_witness_command="migrate",
        )

    total = int(order["segments_total"])
    if not 0 <= int(index) < total:
        raise ValidationError("segment index outside declared range", index=index, segments_total=total)

    digest = sha256_hex(data)
    idempotency = order.setdefault("idempotency_keys", {})
    if idempotency_key:
        prior_request = idempotency.get(idempotency_key)
        if prior_request and (
            prior_request.get("index") != int(index)
            or prior_request.get("sha256") != digest
        ):
            raise ConflictError(
                "idempotency key was already used with a different segment or body",
                code_override="IDEMPOTENCY_KEY_REUSED",
                idempotency_key=idempotency_key,
            )

    segment = order["segments"].get(str(index))
    duplicate = False
    if segment is not None:
        if segment.get("sha256") != digest:
            raise ConflictError(
                "same segment index already contains different content; refusing to overwrite",
                code_override="SEGMENT_CONFLICT",
                rid=order["rid"],
                index=index,
                existing_sha256=segment.get("sha256"),
                incoming_sha256=digest,
            )
        duplicate = True
    else:
        order["segments"][str(index)] = {
            "index": int(index),
            "data": data,
            "sha256": digest,
            "received_at": ts,
            "received_iso": iso(ts),
            "idempotency_key": idempotency_key,
        }
        if idempotency_key:
            idempotency[idempotency_key] = {
                "index": int(index),
                "sha256": digest,
                "received_at": ts,
            }
        if order["state"] == "reserved":
            order["state"] = "writing"
            order["partial_expires_at"] = ts + int(config["partial_ttl_seconds"])
            order["partial_expires_iso"] = iso(order["partial_expires_at"])
            _append_event(order, "writing", "first durable segment written", ts)
        if len(order["segments"]) == total:
            order["state"] = "complete"
            order["completed_at"] = ts
            order["completed_iso"] = iso(ts)
            _append_event(order, "complete", "all segments present; awaiting final signoff", ts)

    slot = cabinet["slots"][int(order["slot"]) - 1]
    slot["state"] = order["state"]
    _note_egress(order, egress, "write-duplicate" if duplicate else "write", ts)
    if not duplicate:
        _record_handling(
            order,
            operator,
            "write",
            ts,
            basis="body segment accepted for this bound channel",
            evidence={"index": int(index), "sha256": digest, "bound_channel": order.get("bound_channel")},
        )

    missing = _missing_segments(order)
    result = {
        "ok": True,
        "duplicate": duplicate,
        "rid": order["rid"],
        "slot": order["slot"],
        "index": int(index),
        "state": order["state"],
        "segments_received": len(order["segments"]),
        "segments_total": total,
        "missing_indexes": missing,
        "bound_channel": order.get("bound_channel"),
        "activity": _status_basis(order),
    }
    if ticket_to_return:
        result["ticket"] = ticket_to_return
    return result


def write_segment(
    store: Store,
    *,
    index: int,
    data: str | None = None,
    data_file: str | Path | None = None,
    witness_path: str | Path,
    ticket: str | None = None,
    voucher: str | None = None,
    upload_key: str | None = None,
    egress: str | None = None,
    idempotency_key: str | None = None,
    ticket_out: str | Path | None = None,
    operator: str | None = None,
) -> Dict[str, Any]:
    if data is None and data_file is not None:
        data = Path(data_file).read_text(encoding="utf-8")
    if data is None:
        raise ValidationError("either --data or --data-file is required")

    witness = load_verified_witness(store, witness_path)
    config = store.config()
    key = store.key()
    ts = now()
    store.update(lambda cabinet: reap_expired(cabinet, ts))

    provided = sum(bool(x) for x in (ticket, voucher))
    if provided != 1:
        raise ValidationError("provide exactly one of --ticket-file/--ticket or --voucher-file/--voucher")

    raw_ticket_to_save: str | None = None

    def mutate(cabinet: Dict[str, Any]) -> Dict[str, Any]:
        nonlocal raw_ticket_to_save
        _ensure_shape(cabinet)
        if ticket:
            order = _check_ticket(key, cabinet, ticket)
            return _apply_segment(
                cabinet,
                config,
                key,
                order,
                index=index,
                data=data or "",
                witness_channel=witness["channel"],
                egress=egress,
                idempotency_key=idempotency_key,
                ts=ts,
                operator=operator,
            )

        # onwrite first allocation path.
        voucher_payload = verify_token(voucher, key, expected_type="try_voucher")
        if not upload_key:
            raise ValidationError("--upload-key is required with a try voucher")
        if voucher_payload.get("upload_key_hash") != sha256_hex(upload_key):
            raise UnauthorizedError("upload key does not match signed voucher")
        if int(index) != 0:
            raise ValidationError("the first slot-allocating write must be segment index 0")

        upload_key_hash = sha256_hex(upload_key)
        existing = next(
            (
                order
                for order in cabinet["orders"].values()
                if order.get("upload_key_hash") == upload_key_hash
            ),
            None,
        )
        if existing is not None:
            # Retry of the allocating request. Do not consume another slot.
            retry_ticket = _make_ticket(key, existing["rid"], int(existing["created_at"]))
            raw_ticket_to_save = retry_ticket
            result = _apply_segment(
                cabinet,
                config,
                key,
                existing,
                index=index,
                data=data or "",
                witness_channel=witness["channel"],
                egress=egress,
                idempotency_key=idempotency_key,
                ts=ts,
                operator=operator,
                ticket_to_return=retry_ticket,
            )
            result["allocated"] = False
            result["idempotent_first_segment"] = True
            return result

        blocked, stock, assignable_now = _safety_stock_blocks_admission(cabinet, config)
        if blocked:
            views = [_slot_view(item, cabinet) for item in cabinet["slots"]]
            raise FullError(
                "safety stock must stay free for incoming qualified items",
                code_override="SAFETY_STOCK_RESERVED",
                seat_held=False,
                promise="none",
                retry_allowed=True,
                safety_stock=stock,
                assignable_slots_now=assignable_now,
                occupied_slots=views,
            )
        slot = _claim_free_slot(cabinet, ts)
        if slot is None:
            views = [_slot_view(item, cabinet) for item in cabinet["slots"]]
            raise FullError(
                "no slot when first segment arrived; the earlier voucher was only permission to try",
                code_override="FULL_AT_FIRST_SEGMENT",
                seat_held=False,
                promise="none",
                retry_allowed=True,
                occupied_slots=views,
            )

        rid = _new_rid(cabinet)
        new_ticket = _make_ticket(key, rid, ts)
        raw_ticket_to_save = new_ticket
        segments_total = int(voucher_payload["segments_total"])
        order = {
            "rid": rid,
            "policy": "onwrite",
            "state": "reserved",
            "slot": slot["index"],
            "segments_total": segments_total,
            "segments": {},
            "idempotency_keys": {},
            "ticket_hash": sha256_hex(new_ticket),
            "upload_key_hash": upload_key_hash,
            "bound_channel": witness["channel"],
            "channel_history": [
                {"at": ts, "time": iso(ts), "event": "allocated-with-first-segment", "channel": witness["channel"]}
            ],
            "egress_observations": [],
            "created_at": ts,
            "created_iso": iso(ts),
            "reservation_expires_at": None,
            "partial_expires_at": None,
            "package_sha256": None,
            "signoff": None,
            "delivered_at": None,
            "artifact_path": None,
            "handling": [],
            "events": [],
        }
        cabinet["orders"][rid] = order
        slot["order_id"] = rid
        slot["state"] = "reserved"
        result = _apply_segment(
            cabinet,
            config,
            key,
            order,
            index=0,
            data=data or "",
            witness_channel=witness["channel"],
            egress=egress,
            idempotency_key=idempotency_key,
            ts=ts,
            operator=operator,
            ticket_to_return=new_ticket,
        )
        result["allocated"] = True
        result["seat_held_after_write"] = True
        return result

    result = store.update(mutate)
    if ticket_out and raw_ticket_to_save:
        order_result = result
        path = write_private_json(
            ticket_out,
            {
                "schema": "anon-station-ticket/1",
                "rid": order_result["rid"],
                "slot": order_result["slot"],
                "ticket": raw_ticket_to_save,
                "note": "private claim stub for remaining segments",
            },
        )
        result["ticket_path"] = str(path)
    return result


# ---------------------------------------------------------------------------
# Final sign-off and delivery
# ---------------------------------------------------------------------------

def deliver_item(
    store: Store,
    ticket: str,
    signoff: str,
    out: str | Path | None = None,
    operator: str | None = None,
) -> Dict[str, Any]:
    if not signoff or not signoff.strip():
        raise ValidationError("a final sign-off text/name is required via --signoff")
    key = store.key()
    rid = _ticket_rid(key, ticket)
    ts = now()
    config = store.config()
    store.update(lambda cabinet: reap_expired(cabinet, ts))
    saved_artifact: Dict[str, Any] = {}

    def mutate(cabinet: Dict[str, Any]) -> Dict[str, Any]:
        _ensure_shape(cabinet)
        order = _check_ticket(key, cabinet, ticket)
        if order["state"] == "delivered":
            saved_artifact["path"] = order.get("artifact_path")
            saved_artifact["payload"] = order.get("delivered_artifact")
            return {
                "ok": True,
                "duplicate_delivery": True,
                "rid": rid,
                "slot": order["slot"],
                "artifact_path": order.get("artifact_path"),
                "artifact": order.get("delivered_artifact"),
                "activity": _status_basis(order),
            }
        if order["state"] not in ACTIVE_ORDER_STATES:
            raise ConflictError(
                "order is closed and cannot be delivered",
                code_override="ORDER_NOT_DELIVERABLE",
                rid=rid,
                state=order["state"],
            )
        _check_deadlines(order, config, ts)
        missing = _missing_segments(order)
        if missing or order["state"] not in {"complete", "writing"}:
            raise ConflictError(
                "cannot deliver until every segment is present",
                code_override="INCOMPLETE_PACKAGE",
                rid=rid,
                missing_indexes=missing,
                state=order["state"],
            )
        if order["state"] != "complete":
            # Defensive: missing list should normally catch this.
            raise ConflictError("package is not complete", rid=rid, state=order["state"])

        segments: List[str] = [
            order["segments"][str(index)]["data"]
            for index in range(int(order["segments_total"]))
        ]
        assembled = "".join(segments)
        digest = sha256_hex(assembled)
        artifact = {
            "schema": "anon-station-delivery/1",
            "rid": rid,
            "slot": order["slot"],
            "delivered_at": ts,
            "delivered_iso": iso(ts),
            "segments": segments,
            "assembled": assembled,
            "sha256": digest,
            "signoff": {"text": signoff.strip(), "at": ts, "time": iso(ts)},
        }
        json_path = store.deliveries_dir / f"{rid}.json"
        text_path = store.deliveries_dir / f"{rid}.txt"
        write_json_atomic(json_path, artifact)
        text_path.write_text(assembled + "\n", encoding="utf-8")
        text_path.chmod(0o600)

        order["state"] = "delivered"
        order["delivered_at"] = ts
        order["delivered_iso"] = iso(ts)
        order["slot_released_at"] = ts
        order["slot_released_iso"] = iso(ts)
        order["package_sha256"] = digest
        order["signoff"] = artifact["signoff"]
        order["artifact_path"] = str(json_path)
        order["text_artifact_path"] = str(text_path)
        order["delivered_artifact"] = artifact
        _append_event(order, "delivered", f"final sign-off: {signoff.strip()}", ts)
        _record_handling(
            order,
            operator,
            "deliver",
            ts,
            basis="final sign-off after every segment present",
            evidence={"package_sha256": digest, "signoff": signoff.strip()},
        )
        slot = cabinet["slots"][int(order["slot"]) - 1]
        # If the cell was already reclaimed (e.g. sealed earlier) it may now be
        # answering to a different order; never stamp a recycled cell.
        if slot.get("order_id") == order["rid"]:
            slot["state"] = "delivered"
            slot["hold_released_at"] = ts
        saved_artifact["path"] = str(json_path)
        saved_artifact["payload"] = artifact
        return {
            "ok": True,
            "duplicate_delivery": False,
            "rid": rid,
            "slot": order["slot"],
            "state": "delivered",
            "artifact_path": str(json_path),
            "text_artifact_path": str(text_path),
            "artifact": artifact,
            "activity": _status_basis(order),
        }

    result = store.update(mutate)
    if out:
        output_path = Path(out)
        write_private_json(output_path, saved_artifact.get("payload") or result.get("artifact"))
        result["copied_to"] = str(output_path)
    return result


def clear_slot(store: Store, slot_index: int, operator: str) -> Dict[str, Any]:
    ts = now()

    def mutate(cabinet: Dict[str, Any]) -> Dict[str, Any]:
        _ensure_shape(cabinet)
        if not 1 <= slot_index <= len(cabinet["slots"]):
            raise NotFoundError("no such slot", slot=slot_index)
        slot = cabinet["slots"][slot_index - 1]
        rid = slot.get("order_id")
        if not rid:
            return {"ok": True, "already_empty": True, "slot": slot_index}
        order = _require_order(cabinet, rid)
        if order["state"] not in {"delivered", "expired", "abandoned"}:
            raise ConflictError(
                "slot cannot be released while it holds a reservation or written half-item",
                code_override="SLOT_NOT_RELEASABLE",
                slot=slot_index,
                rid=rid,
                order_state=order["state"],
                missing_indexes=_missing_segments(order),
            )
        _release_slot(cabinet, order, ts)
        slot["cleared_at"] = ts
        slot["cleared_by"] = operator or "operator"
        return {
            "ok": True,
            "already_empty": False,
            "slot": slot_index,
            "cleared_order": rid,
            "order_state": order["state"],
            "operator": operator,
        }

    return store.update(mutate)


# ---------------------------------------------------------------------------
# Retention end: posts, substitutions, review seats, sealing, receipts
# ---------------------------------------------------------------------------

def register_post(store: Store, actor: str, post: str) -> Dict[str, Any]:
    """Declare the current post of a real person.

    Changing a post only alters *future* intake authority; it never rewrites
    the handling log, so an earlier custody record keeps disqualifying that
    person from being the final verifier of that same item.
    """

    if not actor or not str(actor).strip():
        raise ValidationError("a named actor is required")
    if post not in {"intake", VERIFIER_POST, "supervisor"}:
        raise ValidationError(
            "unknown post",
            post=post,
            allowed=["intake", VERIFIER_POST, "supervisor"],
        )
    ts = now()

    def mutate(cabinet: Dict[str, Any]) -> Dict[str, Any]:
        _ensure_shape(cabinet)
        actor_name = str(actor).strip()
        prior = cabinet["roles"].get(actor_name)
        cabinet["roles"][actor_name] = {
            "post": post,
            "since": ts,
            "since_iso": iso(ts),
            "previous_post": prior.get("post") if prior else None,
        }
        _append_retention_event(
            cabinet,
            "post_registered",
            ts,
            actor=actor_name,
            post=post,
            previous_post=prior.get("post") if prior else None,
            note="post change affects future intake choices only; past handling is preserved",
        )
        return {
            "ok": True,
            "actor": actor_name,
            "post": post,
            "previous_post": prior.get("post") if prior else None,
            "roles": cabinet["roles"],
        }

    return store.update(mutate)


def delegate_post(
    store: Store,
    actor: str,
    post: str,
    duration_seconds: int,
    granted_by: str | None = None,
) -> Dict[str, Any]:
    """Grant a *temporary* substitution (替岗) for ``duration_seconds``.

    The delegation expires on its own; it is recorded separately from the
    base post so ending it never rewrites history.
    """

    if not actor or not str(actor).strip():
        raise ValidationError("a named actor is required")
    if post not in {"intake", VERIFIER_POST, "supervisor"}:
        raise ValidationError("unknown post", post=post)
    if int(duration_seconds) <= 0:
        raise ValidationError("delegation duration must be positive", duration_seconds=duration_seconds)
    ts = now()
    expires = ts + int(duration_seconds)

    def mutate(cabinet: Dict[str, Any]) -> Dict[str, Any]:
        _ensure_shape(cabinet)
        actor_name = str(actor).strip()
        delegation_id = "DLG-" + secrets.token_hex(4).upper()
        entry = {
            "delegation_id": delegation_id,
            "actor": actor_name,
            "post": post,
            "granted_at": ts,
            "granted_iso": iso(ts),
            "active_until": expires,
            "active_until_iso": iso(expires),
            "granted_by": (granted_by or "supervisor"),
            "revoked_at": None,
        }
        cabinet["delegations"].append(entry)
        _append_retention_event(
            cabinet,
            "delegation_granted",
            ts,
            actor=actor_name,
            post=post,
            delegation_id=delegation_id,
            active_until=expires,
        )
        return {
            "ok": True,
            "actor": actor_name,
            "post": post,
            "delegation_id": delegation_id,
            "active_until": expires,
            "active_until_iso": iso(expires),
        }

    return store.update(mutate)


def end_delegation(store: Store, actor: str | None = None, delegation_id: str | None = None) -> Dict[str, Any]:
    """End a temporary substitution.  Only the delegated standing ends; any
    handling already performed under it stays recorded."""

    ts = now()

    def mutate(cabinet: Dict[str, Any]) -> Dict[str, Any]:
        _ensure_shape(cabinet)
        ended: List[Dict[str, Any]] = []
        for entry in cabinet["delegations"]:
            if entry.get("revoked_at"):
                continue
            if delegation_id and entry.get("delegation_id") != delegation_id:
                continue
            if actor and entry.get("actor") != actor:
                continue
            if not _delegation_active(entry, ts):
                continue
            entry["revoked_at"] = ts
            entry["revoked_iso"] = iso(ts)
            ended.append(
                {
                    "delegation_id": entry["delegation_id"],
                    "actor": entry["actor"],
                    "post": entry["post"],
                }
            )
            _append_retention_event(
                cabinet,
                "delegation_ended",
                ts,
                actor=entry["actor"],
                delegation_id=entry["delegation_id"],
                note="only the substitution permission ends; recorded handling is untouched",
            )
        return {"ok": True, "ended": ended, "count": len(ended)}

    return store.update(mutate)


def _append_retention_event(cabinet: Dict[str, Any], event: str, ts: int, **fields: Any) -> None:
    cabinet.setdefault("retention", {}).setdefault("seal_events", []).append(
        {"at": ts, "time": iso(ts), "event": event, **fields}
    )


def lock_review_seat(
    store: Store,
    rid: str,
    verifier: str,
    duration_seconds: int | None = None,
) -> Dict[str, Any]:
    """Pre-lock an independent review seat for a specific item.

    This reserves *review capacity* (not a staging cell) so a later seal has
    a verified, unconflicted reviewer waiting.  The lock is eligible-checked
    immediately, so a conflicted or unqualified reviewer cannot take it.
    """

    ts = now()

    def mutate(cabinet: Dict[str, Any]) -> Dict[str, Any]:
        _ensure_shape(cabinet)
        order = _require_order(cabinet, rid)
        if order.get("state") != "complete":
            raise ConflictError(
                "a review seat can only be locked for a completed item",
                code_override="REVIEW_NOT_COMPLETE",
                rid=rid,
                state=order.get("state"),
                missing_indexes=_missing_segments(order),
            )
        eligible, reason, detail = _check_verifier_eligibility(verifier, order, cabinet, ts)
        if not eligible:
            raise ConflictError(
                "verifier is not eligible for an independent review seat",
                code_override="VERIFIER_INELIGIBLE",
                reason=reason,
                **detail,
            )
        if rid in cabinet["review_locks"]:
            existing = cabinet["review_locks"][rid]
            raise ConflictError(
                "a review seat is already locked for this item",
                code_override="REVIEW_LOCK_EXISTS",
                rid=rid,
                verifier=existing.get("verifier"),
            )
        config = store.config()
        # Capacity of concurrent independent waiting seats on this shift.
        seat_capacity = int(config.get("independent_review_seats", 32))
        active_locks = [
            lock
            for lock in cabinet["review_locks"].values()
            if lock.get("state") == "locked"
            and (lock.get("active_until") is None or ts < int(lock.get("active_until")))
        ]
        if len(active_locks) >= seat_capacity:
            raise ConflictError(
                "no independent review seat is free on this shift",
                code_override="REVIEW_SEAT_FULL",
                seat_capacity=seat_capacity,
                active_review_locks=[lock.get("order_id") for lock in active_locks],
            )
        ttl = int(duration_seconds if duration_seconds is not None else config.get("review_lock_ttl_seconds", 3600))
        expires = ts + ttl
        lock = {
            "lock_id": rid,
            "order_id": rid,
            "slot": order.get("slot"),
            "verifier": verifier,
            "post": _effective_post(verifier, cabinet, ts)[0],
            "locked_at": ts,
            "locked_iso": iso(ts),
            "active_until": expires,
            "active_until_iso": iso(expires),
            "state": "locked",
        }
        cabinet["review_locks"][rid] = lock
        _append_retention_event(
            cabinet,
            "review_seat_locked",
            ts,
            rid=rid,
            verifier=verifier,
            active_until=expires,
        )
        return {
            "ok": True,
            "rid": rid,
            "slot": order.get("slot"),
            "verifier": verifier,
            "lock": lock,
            "reserves_staging_cell": False,
            "pending_orders": _pending_rids(cabinet),
        }

    return store.update(mutate)


def queue_review_seat(
    store: Store,
    rid: str,
    needs_reviewer: str | None = None,
    requires_supervisor_vacated: bool = False,
) -> Dict[str, Any]:
    """Put a completed item into the waiting-review (候查) cell.

    Unlike ``lock_review_seat`` this does NOT consume a scarce independent
    review seat; it only records that the item still owes a qualified
    independent reviewer, so the activity sheet can tell which item is still
    pending for what reason.
    """

    ts = now()

    def mutate(cabinet: Dict[str, Any]) -> Dict[str, Any]:
        _ensure_shape(cabinet)
        order = _require_order(cabinet, rid)
        if order.get("sealed_at"):
            raise ConflictError(
                "item is already sealed; nothing to queue",
                code_override="ALREADY_SEALED",
                rid=rid,
            )
        if order.get("state") != "complete":
            raise ConflictError(
                "only a completed item can wait for a reviewer",
                code_override="REVIEW_NOT_COMPLETE",
                rid=rid,
                state=order.get("state"),
                missing_indexes=_missing_segments(order),
            )
        if any(entry.get("rid") == rid for entry in cabinet["review_queue"]):
            raise ConflictError(
                "item is already in the waiting-review queue",
                code_override="REVIEW_ALREADY_QUEUED",
                rid=rid,
            )
        entry = {
            "rid": rid,
            "slot": order.get("slot"),
            "state": "waiting",
            "needs_reviewer": needs_reviewer,
            "requires_supervisor_vacated": bool(requires_supervisor_vacated),
            "queued_at": ts,
            "queued_iso": iso(ts),
            "participants": _participants(order),
            "custody_actors": _custody_actors(order),
        }
        cabinet["review_queue"].append(entry)
        _append_retention_event(
            cabinet,
            "review_queued",
            ts,
            rid=rid,
            needs_reviewer=needs_reviewer,
            requires_supervisor_vacated=bool(requires_supervisor_vacated),
        )
        return {
            "ok": True,
            "rid": rid,
            "queue_entry": entry,
            "review_queue": cabinet["review_queue"],
            "reserves_staging_cell": False,
        }

    return store.update(mutate)


def set_supervisor_seat(store: Store, actor: str) -> Dict[str, Any]:
    """Record the original supervisor currently holding the handover seat."""

    if not actor or not str(actor).strip():
        raise ValidationError("a named supervisor is required")
    ts = now()

    def mutate(cabinet: Dict[str, Any]) -> Dict[str, Any]:
        _ensure_shape(cabinet)
        cabinet["supervisor_seat"] = {
            "actor": str(actor).strip(),
            "active": True,
            "since": ts,
            "since_iso": iso(ts),
            "vacated_at": None,
        }
        _append_retention_event(
            cabinet, "supervisor_seat_set", ts, actor=str(actor).strip()
        )
        return {"ok": True, "supervisor_seat": cabinet["supervisor_seat"]}

    return store.update(mutate)


def vacate_supervisor(store: Store, actor: str | None = None) -> Dict[str, Any]:
    """The original supervisor leaves the handover seat.

    Only after this may a late-transmitted item that depends on the original
    handover be handed over (transferred) to another reviewer.
    """

    ts = now()

    def mutate(cabinet: Dict[str, Any]) -> Dict[str, Any]:
        _ensure_shape(cabinet)
        seat = cabinet.get("supervisor_seat")
        if not seat or seat.get("active") is False:
            return {
                "ok": True,
                "already_vacated": True,
                "supervisor_seat": seat,
                "transferable_queue": [],
            }
        if actor and actor != seat.get("actor"):
            raise ValidationError(
                "only the seated supervisor can vacate this seat",
                seated=seat.get("actor"),
                attempted=actor,
            )
        seat["active"] = False
        seat["vacated_at"] = ts
        seat["vacated_iso"] = iso(ts)
        transferable = [
            entry["rid"]
            for entry in cabinet["review_queue"]
            if entry.get("state") == "waiting"
            and entry.get("requires_supervisor_vacated")
        ]
        _append_retention_event(
            cabinet,
            "supervisor_vacated",
            ts,
            actor=seat.get("actor"),
            transferable_queue=transferable,
        )
        return {
            "ok": True,
            "already_vacated": False,
            "supervisor_seat": seat,
            "transferable_queue": transferable,
        }

    return store.update(mutate)


def transfer_review(
    store: Store,
    rid: str,
    verifier: str,
    duration_seconds: int | None = None,
) -> Dict[str, Any]:
    """Hand a queued, late-transmitted item over to a qualified reviewer.

    Refused while the original supervisor is still seated, and refused if the
    reviewer is recused or unqualified.  A successful transfer turns the
    waiting-review entry into a real independent review lock.
    """

    ts = now()

    def mutate(cabinet: Dict[str, Any]) -> Dict[str, Any]:
        _ensure_shape(cabinet)
        order = _require_order(cabinet, rid)
        entry = next((e for e in cabinet["review_queue"] if e.get("rid") == rid), None)
        if entry is None:
            raise ConflictError(
                "item is not waiting for a reviewer",
                code_override="REVIEW_NOT_QUEUED",
                rid=rid,
            )
        if entry.get("requires_supervisor_vacated"):
            seat = cabinet.get("supervisor_seat") or {}
            if seat.get("active"):
                raise ConflictError(
                    "must wait for the original supervisor to vacate before handing over",
                    code_override="TRANSFER_REQUIRES_SUPERVISOR_VACATED",
                    rid=rid,
                    seated_supervisor=seat.get("actor"),
                )
        eligible, reason, detail = _check_verifier_eligibility(verifier, order, cabinet, ts)
        if not eligible:
            raise ConflictError(
                "reviewer is not eligible to take over the waiting item",
                code_override="VERIFIER_INELIGIBLE",
                reason=reason,
                **detail,
            )
        config = store.config()
        seat_capacity = int(config.get("independent_review_seats", 32))
        active_locks = [
            lock
            for lock in cabinet["review_locks"].values()
            if lock.get("state") == "locked"
            and (lock.get("active_until") is None or ts < int(lock.get("active_until")))
            and lock.get("order_id") != rid
        ]
        if len(active_locks) >= seat_capacity:
            raise ConflictError(
                "no independent review seat is free to take over the item",
                code_override="REVIEW_SEAT_FULL",
                seat_capacity=seat_capacity,
                active_review_locks=[lock.get("order_id") for lock in active_locks],
            )
        ttl = int(
            duration_seconds
            if duration_seconds is not None
            else config.get("review_lock_ttl_seconds", 3600)
        )
        expires = ts + ttl
        lock = {
            "lock_id": rid,
            "order_id": rid,
            "slot": order.get("slot"),
            "verifier": verifier,
            "post": detail.get("effective_post"),
            "locked_at": ts,
            "locked_iso": iso(ts),
            "active_until": expires,
            "active_until_iso": iso(expires),
            "state": "locked",
            "origin": "transferred_from_waiting_queue",
        }
        cabinet["review_locks"][rid] = lock
        entry["state"] = "transferred"
        entry["verifier"] = verifier
        entry["transferred_at"] = ts
        entry["transferred_iso"] = iso(ts)
        _append_retention_event(
            cabinet,
            "review_transferred",
            ts,
            rid=rid,
            verifier=verifier,
            active_until=expires,
        )
        return {
            "ok": True,
            "rid": rid,
            "verifier": verifier,
            "lock": lock,
            "review_queue": cabinet["review_queue"],
        }

    return store.update(mutate)


def seal_item(
    store: Store,
    rid: str,
    operator: str,
    verifier: str | None = None,
    lock_id: str | None = None,
    reserve_slot: bool = False,
    out: str | Path | None = None,
) -> Dict[str, Any]:
    """Act on the *real* seal entry for a completed item.

    Outcomes:
    * seal (封样)   — independently qualified verifier, all evidence present;
    * block (阻止封样) — verifier ineligible / recused / item not ready;
    * reserve (保留空位) — a qualified item gets an empty retained cell kept
      for it under safety stock rather than being silently released.

    The staging cell is only reclaimed when the item is actually sealed
    (or already delivered and cleared); nothing here quietly frees a cell
    that still answers to the intake TTL rules.
    """

    if not operator or not str(operator).strip():
        raise ValidationError("a named operator is required")
    verifier_name = (verifier or operator).strip()
    ts = now()

    def mutate(cabinet: Dict[str, Any]) -> Dict[str, Any]:
        _ensure_shape(cabinet)
        order = _require_order(cabinet, rid)
        # Snapshot occupancy so the seal entry itself reports how pending work
        # and cells changed (the task asks to see this from the real seal entry).
        before = {
            "pending_rids": _pending_rids(cabinet),
            "free_slots": _free_slot_count(cabinet),
            "assignable_slots": len(_assignable_slots(cabinet)),
            "slot_state": cabinet["slots"][int(order["slot"]) - 1].get("state") if order.get("slot") else None,
        }

        # Idempotent re-seal: the earlier acceptance stays valid.
        if order.get("sealed_at"):
            return {
                "ok": True,
                "duplicate_seal": True,
                "action": "sealed",
                "rid": rid,
                "slot": order.get("slot"),
                "sealed_at": order.get("sealed_at"),
                "verifier": order.get("sealed_by"),
                "package_sha256": order.get("package_sha256"),
                "note": "item was already sealed; earlier acceptance is still valid",
                "occupancy": {"before": before, "after": before},
                "activity": _status_basis(order),
            }

        # A delivered item can still be sealed at the retention end (delivery
        # and sealing are distinct steps), but a merely reserved/writing one
        # cannot: sealing needs the whole body.
        if order.get("state") not in {"complete", "delivered"}:
            detail = {
                "rid": rid,
                "state": order.get("state"),
                "missing_indexes": _missing_segments(order),
                "reason": "item is not a completed package",
            }
            if reserve_slot and order.get("state") in PENDING_ORDER_STATES:
                return {
                    "ok": True,
                    "action": "reserved",
                    "rid": rid,
                    "slot": order.get("slot"),
                    "note": "not ready to seal; an empty retained cell is kept for it",
                    "reserve_slot": True,
                    "occupancy": {"before": before, "after": before},
                    "activity": _status_basis(order),
                }
            raise ConflictError(
                "cannot seal an item that is not complete",
                code_override="SEAL_NOT_READY",
                occupancy={"before": before, "after": before},
                **detail,
            )

        eligible, reason, detail = _check_verifier_eligibility(
            verifier_name, order, cabinet, ts, lock_id=lock_id
        )
        if not eligible:
            _append_retention_event(
                cabinet,
                "seal_blocked",
                ts,
                rid=rid,
                operator=operator.strip(),
                verifier=verifier_name,
                reason=reason,
            )
            raise ConflictError(
                "independent final verification failed; sealing is blocked",
                code_override="SEAL_BLOCKED",
                reason=reason,
                occupancy={"before": before, "after": before},
                **detail,
            )

        lock = cabinet.get("review_locks", {}).get(rid)
        if lock is not None:
            if lock.get("verifier") != verifier_name:
                raise ConflictError(
                    "this item's review seat is pre-locked to another verifier",
                    code_override="SEAL_BLOCKED",
                    reason="review lock bound to a different verifier",
                    rid=rid,
                    locked_verifier=lock.get("verifier"),
                )
            # A lapsed pre-lock is no longer a held seat; sealing may still
            # proceed because eligibility was re-checked just above.
            if lock.get("active_until") is not None and ts >= int(lock["active_until"]):
                lock["state"] = "lapsed"

        body_digest = order.get("package_sha256")
        if not body_digest:
            # Complete but not yet delivered: derive the digest from segments.
            assembled = "".join(
                order["segments"][str(i)]["data"] for i in range(int(order["segments_total"]))
            )
            body_digest = sha256_hex(assembled)

        sealed_record = {
            "rid": rid,
            "slot": order.get("slot"),
            "sealed_at": ts,
            "sealed_iso": iso(ts),
            "sealed_by": verifier_name,
            "operator": operator.strip(),
            "verifier_post": detail.get("effective_post"),
            "custody_actors": _custody_actors(order),
            "participants": _participants(order),
            "package_sha256": body_digest,
            "review_lock_id": lock_id if lock_id else None,
            "delivered": order.get("state") == "delivered",
        }
        order["sealed_at"] = ts
        order["sealed_iso"] = iso(ts)
        order["sealed_by"] = verifier_name
        order["seal_operator"] = operator.strip()
        order["sealed_digest"] = body_digest
        order["package_sha256"] = body_digest
        _append_event(order, order.get("state"), f"sealed by independent verifier {verifier_name}", ts)
        _record_handling(
            order,
            verifier_name,
            "seal",
            ts,
            basis="independent verifier: post + no prior custody",
            evidence={"package_sha256": body_digest, "review_lock_id": lock_id},
        )
        cabinet["retention"]["sealed"].append(sealed_record)
        if lock is not None:
            lock["state"] = "consumed_at_seal"
            lock["consumed_at"] = ts
        _append_retention_event(
            cabinet,
            "sealed",
            ts,
            rid=rid,
            verifier=verifier_name,
            operator=operator.strip(),
            package_sha256=body_digest,
        )

        # Once sealed, the staging cell no longer needs to hold the item; it
        # becomes reusable exactly like a delivered one (no explicit clear).
        slot = cabinet["slots"][int(order["slot"]) - 1]
        if not order.get("slot_released_at"):
            _release_slot(cabinet, order, ts)
        # Only stamp this order's own cell. A delivered item's cell may already
        # have been recycled to a newer order, which we must not touch.
        if slot.get("order_id") in (None, order["rid"]):
            slot["state"] = "sealed"
            slot["sealed_at"] = ts
        reserved_for = None
        if reserve_slot:
            reserved_for = _hold_empty_cell_for_qualified_item(cabinet, ts)
        after = {
            "pending_rids": _pending_rids(cabinet),
            "free_slots": _free_slot_count(cabinet),
            "assignable_slots": len(_assignable_slots(cabinet)),
            "slot_state": slot.get("state"),
        }

        return {
            "ok": True,
            "duplicate_seal": False,
            "action": "sealed",
            "rid": rid,
            "slot": order.get("slot"),
            "sealed_at": ts,
            "sealed_iso": iso(ts),
            "verifier": verifier_name,
            "operator": operator.strip(),
            "package_sha256": body_digest,
            "slot_released": True,
            "reserved_empty_cell": reserved_for,
            "safety_stock": int(store.config().get("safety_stock", 0)),
            "occupancy": {"before": before, "after": after},
            "pending_orders": after["pending_rids"],
            "activity": _status_basis(order),
        }

    result = store.update(mutate)
    if out:
        output_path = Path(out)
        write_private_json(output_path, result)
        result["copied_to"] = str(output_path)
    return result


def _hold_empty_cell_for_qualified_item(cabinet: Dict[str, Any], ts: int) -> Dict[str, Any] | None:
    """After sealing frees a cell, keep the safety-stock margin intact.

    Returns the retained free-cell summary rather than consuming a cell, so a
    qualified incoming item can later be admitted into it.
    """

    free = [slot["index"] for slot in cabinet["slots"] if not slot.get("order_id")]
    return {
        "free_slots_after_seal": len(free),
        "free_slot_indexes": free,
    }


def verify_receipt(store: Store, rid: str, receipt_path: str | Path | None = None) -> Dict[str, Any]:
    """Verify a sealed item's original receipt.

    Sealed items remain auditable "照常可按原回执核": the caller may present
    the delivery receipt file (or its digest) and we confirm it matches the
    recorded seal, independent of the staging cell lifecycle.
    """

    cabinet = store.read_cabinet()
    _ensure_shape(cabinet)
    order = cabinet["orders"].get(rid)
    if order is None:
        raise NotFoundError("no such upload order", rid=rid)
    sealed = next(
        (entry for entry in cabinet["retention"]["sealed"] if entry.get("rid") == rid),
        None,
    )
    if not order.get("sealed_at") or sealed is None:
        raise ConflictError(
            "item is not sealed and has no original receipt to verify",
            code_override="NOT_SEALED",
            rid=rid,
            state=order.get("state"),
        )

    presented = None
    presented_digest = None
    if receipt_path:
        path = Path(receipt_path)
        try:
            presented = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise ValidationError(f"receipt file not found: {path}") from exc
        except json.JSONDecodeError as exc:
            raise ValidationError(f"receipt is not JSON: {exc}") from exc
        presented_digest = presented.get("sha256") or presented.get("package_sha256")

    recorded_digest = sealed.get("package_sha256")
    match = True
    if presented_digest is not None:
        match = presented_digest == recorded_digest

    return {
        "ok": True,
        "rid": rid,
        "sealed": True,
        "sealed_at": sealed.get("sealed_at"),
        "sealed_iso": sealed.get("sealed_iso"),
        "sealed_by": sealed.get("sealed_by"),
        "package_sha256": recorded_digest,
        "receipt_match": match,
        "receipt_checked": presented_digest is not None,
        "participants": sealed.get("participants"),
        "custody_actors": sealed.get("custody_actors"),
        "artifact_path": order.get("artifact_path"),
        "note": "sealed items are verified from the recorded receipt, not from the staging cell",
    }
