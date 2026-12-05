"""装载残签瓶片交班演示袋（fixtures/bottle-bag-demo.json）。

用法（容器内）：
    docker compose exec -T backend python -m scripts.seed_bottle_handoff

重复执行按袋名幂等：已存在时直接回读当前交班结果，不重复写事件/审计。
"""
import json
from pathlib import Path

from src.config import settings
from src.database import pool
from src.enums import Role
from src.models import users
from src.schemas.bottle_handoff import (
    BottleBagCreate,
    RecognitionInput,
    SignOffInput,
)
from src.security import password_digest
from src.services import bottle_handoff as service

FIXTURE_PATH = Path(__file__).resolve().parents[1] / "fixtures" / "bottle-bag-demo.json"


def seed_demo_bag() -> dict:
    fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    with pool.connection() as conn:
        analyst = users.by_username(conn, Role.ANALYST.value)
        reviewer = users.by_username(conn, Role.REVIEWER.value)
        if analyst is None or reviewer is None:
            if len(settings.demo_password) < 12:
                raise RuntimeError("Set DEMO_PASSWORD before seeding the bottle bag.")
            for role in Role:
                if users.by_username(conn, role.value) is None:
                    users.insert(conn, role.value, role.value,
                                 password_digest(settings.demo_password))
            analyst = users.by_username(conn, Role.ANALYST.value)
            reviewer = users.by_username(conn, Role.REVIEWER.value)
        existing = None
        row = conn.execute("SELECT id FROM bottle_bags WHERE name=%s",
                           (fixture["name"],)).fetchone()
        if row is not None:
            existing = row["id"]

    if existing is not None:
        detail = service.get_bag(existing)
        print(json.dumps({"replayed": True, "bag_id": str(existing),
                          "status": detail["status"],
                          "selected": detail["handoff"]["selected_slice_ids"]},
                         ensure_ascii=False, indent=2))
        return detail

    create = BottleBagCreate(
        name=fixture["name"],
        threshold=fixture.get("threshold", 3.5),
        bottles=fixture["bottles"],
        slices=fixture["slices"],
        labels=fixture.get("labels", {}),
        description=fixture.get("description"),
    )
    detail = service.create_bag(create, analyst["id"])
    bag_id = detail["id"]

    for event in fixture.get("events", []):
        if event["kind"] == "recognition":
            data = RecognitionInput(
                event_id=event.get("event_id"),
                bottle_id=event["bottle_id"],
                candidates=event["candidates"],
                confirmed_at=event.get("confirmed_at"),
                seq=event.get("seq"),
                note=event.get("note"),
            )
            detail = service.add_recognition(bag_id, data, analyst["id"])
        else:
            data = SignOffInput(
                event_id=event.get("event_id"),
                slice_ids=event["slice_ids"],
                confirmed_at=event.get("confirmed_at"),
                seq=event.get("seq"),
                note=event.get("note"),
            )
            detail = service.add_signoff(bag_id, data, reviewer["id"])

    handoff = detail["handoff"]
    print(json.dumps({
        "replayed": False,
        "bag_id": str(bag_id),
        "status": handoff["status"],
        "selected_slice_ids": handoff["selected_slice_ids"],
        "pinned_slice_ids": handoff["pinned_slice_ids"],
        "worst_pairing": handoff["worst_pairing"],
        "versions": handoff["versions"],
    }, ensure_ascii=False, indent=2))
    return detail


if __name__ == "__main__":
    pool.open(wait=True)
    try:
        seed_demo_bag()
    finally:
        pool.close()
