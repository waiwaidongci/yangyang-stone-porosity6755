"""残签瓶片交班业务：持久化袋/事件，调用纯领域引擎重放并快照。

所有读路径都从 ``bottle_bags.spec`` + ``bottle_events`` 重建领域会话，
保证“并发按确认先后、晚到收窄、签收加钉”的规则在任意请求下一致。
"""
from typing import Any
from uuid import UUID

from src.database import pool
from src.domain import bottle_handoff as bh
from src.errors import Problem
from src.models import audit, bottle_bags as store
from src.schemas.bottle_handoff import (
    BottleBagCreate,
    RecognitionInput,
    SignOffInput,
)


def _domain_spec(bag: dict[str, Any], event_rows: list[dict[str, Any]]) -> dict[str, Any]:
    spec = dict(bag["spec"])
    spec["bag_id"] = str(bag["id"])
    events: list[dict[str, Any]] = []
    for row in event_rows:
        event: dict[str, Any] = {
            "kind": row["kind"],
            "event_id": row["event_id"],
            "confirmed_at": row["confirmed_at"],  # datetime 或 None，领域层可归一
            "seq": row["seq"],
        }
        if row["kind"] == bh.EventKind.RECOGNITION.value:
            event["bottle_id"] = row["bottle_id"]
            event["candidates"] = row["candidates"]
        else:
            event["slice_ids"] = row["slice_ids"]
        events.append(event)
    spec["events"] = events
    return spec


def _compute_handoff(conn, bag: dict[str, Any]) -> dict[str, Any]:
    events = store.list_events(conn, bag["id"])
    try:
        return bh.solve_bag(_domain_spec(bag, events))
    except bh.BottleHandoffError as error:
        raise Problem(422, error.code, str(error)) from None


def _detail(conn, bag: dict[str, Any]) -> dict[str, Any]:
    handoff = _compute_handoff(conn, bag)
    version = store.latest_version(conn, bag["id"])
    return {
        "id": bag["id"],
        "name": bag["name"],
        "threshold": float(bag["threshold"]),
        "status": bag["status"],
        "created_by": bag.get("created_by"),
        "created_at": bag["created_at"],
        "updated_at": bag["updated_at"],
        "description": (bag["spec"] or {}).get("description"),
        "bottles": list(bag["spec"]["bottles"]),
        "slices": list(bag["spec"]["slices"]),
        "labels": dict(bag["spec"].get("labels", {})),
        "version": version["version"] if version else handoff.get("version", 0),
        "selected_count": len(handoff.get("selected_slice_ids", [])),
        "handoff": handoff,
    }


def _not_found(bag_id: UUID) -> Problem:
    return Problem(404, "bottle_bag_missing", f"交班袋 {bag_id} 不存在。")


def create_bag(data: BottleBagCreate, actor_id: UUID) -> dict[str, Any]:
    spec = {
        "name": data.name,
        "threshold": data.threshold,
        "bottles": [b.model_dump() for b in data.bottles],
        "slices": [s.model_dump() for s in data.slices],
        "labels": {key: list(value) for key, value in data.labels.items()},
        "description": data.description,
    }
    with pool.connection() as conn:
        inserted = store.insert_bag(conn, data.name, data.threshold, spec, actor_id)
        if inserted is None:
            raise Problem(409, "bottle_bag_name_conflict", "交班袋名称已存在，请换一个名称。")
        bag = store.retrieve(conn, inserted["id"])
        try:
            handoff = bh.solve_bag({**spec, "bag_id": str(bag["id"])})
        except bh.BottleHandoffError as error:
            raise Problem(422, error.code, str(error)) from None
        store.insert_version(conn, bag["id"], handoff)
        store.update_status(conn, bag["id"], handoff["status"])
        audit.record(conn, actor_id, "bottle_bag.created", bag["id"],
                     {"name": data.name, "bottles": len(data.bottles),
                      "slices": len(data.slices), "status": handoff["status"]})
        return _detail(conn, bag)


def list_bags(limit: int, offset: int) -> list[dict[str, Any]]:
    with pool.connection() as conn:
        rows = store.latest(conn, limit, offset)
    return [
        {
            "id": row["id"],
            "name": row["name"],
            "threshold": float(row["threshold"]),
            "status": row["status"],
            "version": row["version"] or 0,
            "selected_count": row["selected_count"] or 0,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
        for row in rows
    ]


def get_bag(bag_id: UUID) -> dict[str, Any]:
    with pool.connection() as conn:
        bag = store.retrieve(conn, bag_id)
        if bag is None:
            raise _not_found(bag_id)
        return _detail(conn, bag)


def handoff_view(bag_id: UUID) -> dict[str, Any]:
    detail = get_bag(bag_id)
    return {"bag_id": str(bag_id), "name": detail["name"], **detail["handoff"]}


def list_events(bag_id: UUID) -> list[dict[str, Any]]:
    with pool.connection() as conn:
        bag = store.retrieve(conn, bag_id)
        if bag is None:
            raise _not_found(bag_id)
        rows = store.list_events(conn, bag_id)
    return [
        {
            "id": str(row["id"]),
            "kind": row["kind"],
            "event_id": row["event_id"],
            "bottle_id": row["bottle_id"],
            "slice_ids": list(row["slice_ids"] or []),
            "candidates": list(row["candidates"] or []),
            "confirmed_at": row["confirmed_at"].isoformat() if row["confirmed_at"] else None,
            "seq": row["seq"],
            "created_at": row["created_at"].isoformat() if row["created_at"] else None,
            "note": (row["payload"] or {}).get("note"),
        }
        for row in rows
    ]


def _append_event(bag_id: UUID, kind: str, data, actor_id: UUID, action: str) -> dict[str, Any]:
    payload = data.model_dump(mode="json")
    with pool.connection() as conn:
        bag = store.retrieve(conn, bag_id, lock=True)
        if bag is None:
            raise _not_found(bag_id)
        if data.event_id and store.find_event(conn, bag_id, data.event_id) is not None:
            # 幂等重放：同一 event_id 不重复写入、不重复快照/审计。
            return _detail(conn, bag)
        store.insert_event(conn, bag_id, kind, payload, actor_id)
        handoff = _compute_handoff(conn, bag)
        store.insert_version(conn, bag_id, handoff)
        store.update_status(conn, bag_id, handoff["status"])
        audit.record(conn, actor_id, action, bag_id,
                     {"event_id": data.event_id,
                      "bottle_id": getattr(data, "bottle_id", None),
                      "slice_ids": payload.get("slice_ids", []),
                      "candidates": payload.get("candidates", []),
                      "status": handoff["status"],
                      "selected": handoff["selected_slice_ids"]})
        return _detail(conn, bag)


def add_recognition(bag_id: UUID, data: RecognitionInput, actor_id: UUID) -> dict[str, Any]:
    try:
        return _append_event(bag_id, bh.EventKind.RECOGNITION.value, data, actor_id,
                            "bottle_label.recognized")
    except bh.BottleHandoffError as error:
        raise Problem(422, error.code, str(error)) from None


def add_signoff(bag_id: UUID, data: SignOffInput, actor_id: UUID) -> dict[str, Any]:
    try:
        return _append_event(bag_id, bh.EventKind.SIGN_OFF.value, data, actor_id,
                            "bottle_slice.signed_off")
    except bh.BottleHandoffError as error:
        raise Problem(422, error.code, str(error)) from None


def reselect(bag_id: UUID) -> dict[str, Any]:
    """确定性重算当前交班回读（事件日志不变，不产生新快照版本）。"""
    return get_bag(bag_id)
