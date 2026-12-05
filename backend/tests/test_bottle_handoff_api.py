"""残签瓶片交班 HTTP 层测试。

仅当设置 ``BOTTLE_TEST_DATABASE_URL`` 指向一个可丢弃的 PostgreSQL 时运行
（表结构由应用 lifespan 中的迁移自动创建）；否则整个模块跳过，纯领域测试
``test_bottle_handoff.py`` 不依赖数据库。

    BOTTLE_TEST_DATABASE_URL=postgresql://lab@127.0.0.1:55432/lab \
    python -m pytest tests/test_bottle_handoff_api.py -q
"""
from __future__ import annotations

import os
import uuid

import pytest

# 没有 psycopg_pool 的精简环境直接跳过本模块（纯领域测试仍可运行）。
pytest.importorskip("psycopg_pool")

URL = os.environ.get("BOTTLE_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="set BOTTLE_TEST_DATABASE_URL to run API tests")

os.environ.setdefault("DATABASE_URL", URL or "")
os.environ.setdefault("JWT_SECRET", "api-test-secret-0123456789abcdef0123456789")
os.environ.setdefault("DEMO_PASSWORD", "Local-stone-2026!")

from fastapi.testclient import TestClient  # noqa: E402

from src.app import app  # noqa: E402
from src.database import pool  # noqa: E402
from src.models import users  # noqa: E402
from src.security import issue_token, password_digest  # noqa: E402


N4_PAYLOAD = {
    "bottles": [
        {"id": "B1", "measured": 20.0}, {"id": "B2", "measured": 22.0},
        {"id": "B3", "measured": 25.0}, {"id": "B4", "measured": 30.0},
    ],
    "slices": [
        {"id": "S1", "estimate": 20.5}, {"id": "S2", "estimate": 23.0},
        {"id": "S3", "estimate": 26.0}, {"id": "S4", "estimate": 33.0},
    ],
    "labels": {
        "B1": ["S1", "S2"], "B2": ["S1", "S2", "S3"],
        "B3": ["S2", "S3", "S4"], "B4": ["S3", "S4"],
    },
}


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as test_client:
        with pool.connection() as conn:
            for role in ("analyst", "reviewer", "reader"):
                if users.by_username(conn, role) is None:
                    users.insert(conn, role, role, password_digest("Local-stone-2026!"))
            ids = {role: users.by_username(conn, role)["id"]
                   for role in ("analyst", "reviewer", "reader")}
        tokens = {role: f"Bearer {issue_token(str(uid))}" for role, uid in ids.items()}
        yield test_client, tokens


def test_full_handoff_flow_and_permissions(client):
    test_client, tokens = client
    ha, hr, hrd = tokens["analyst"], tokens["reviewer"], tokens["reader"]
    name = f"api-e2e-{uuid.uuid4().hex[:12]}"

    r = test_client.get("/api/bottle-bags")
    assert r.status_code == 401

    payload = {"name": name, "threshold": 3.5, **N4_PAYLOAD}
    r = test_client.post("/api/bottle-bags", json=payload, headers={"Authorization": hrd})
    assert r.status_code == 403  # reader 不能建袋

    r = test_client.post("/api/bottle-bags", json=payload, headers={"Authorization": ha})
    assert r.status_code == 201, r.text
    bag = r.json()
    bid = bag["id"]
    assert bag["handoff"]["selected_slice_ids"] == ["S1", "S2", "S3"]
    assert bag["handoff"]["worst_pairing"]["matching"] == {
        "B1": "S2", "B2": "S1", "B3": "S4", "B4": "S3"}

    # 重名冲突
    r = test_client.post("/api/bottle-bags", json=payload, headers={"Authorization": ha})
    assert r.status_code == 409 and r.json()["code"] == "bottle_bag_name_conflict"

    # 认瓶记录（analyst）收窄
    r = test_client.post(f"/api/bottle-bags/{bid}/recognitions",
                         json={"bottle_id": "B4", "candidates": ["S4"], "event_id": "rb-1",
                               "confirmed_at": "2026-12-05T09:02:00+08:00", "seq": 1},
                         headers={"Authorization": ha})
    assert r.status_code == 200, r.text
    assert r.json()["handoff"]["candidate_labels"]["B4"] == ["S4"]
    assert r.json()["handoff"]["selected_slice_ids"] == ["S1", "S2", "S3", "S4"]

    # 非法候选 -> 422
    r = test_client.post(f"/api/bottle-bags/{bid}/recognitions",
                         json={"bottle_id": "B1", "candidates": ["NOPE"]},
                         headers={"Authorization": ha})
    assert r.status_code == 422 and r.json()["code"] == "unknown_candidate_slice"

    # 签收权限：reader 403，reviewer 200
    r = test_client.post(f"/api/bottle-bags/{bid}/sign-offs",
                         json={"slice_ids": ["S1", "S2"], "event_id": "so-1",
                               "confirmed_at": "2026-12-05T09:05:00+08:00", "seq": 2},
                         headers={"Authorization": hrd})
    assert r.status_code == 403
    r = test_client.post(f"/api/bottle-bags/{bid}/sign-offs",
                         json={"slice_ids": ["S1", "S2"], "event_id": "so-1",
                               "confirmed_at": "2026-12-05T09:05:00+08:00", "seq": 2},
                         headers={"Authorization": hr})
    assert r.status_code == 200, r.text
    handoff = r.json()["handoff"]
    assert handoff["pinned_slice_ids"] == ["S1", "S2"]
    assert handoff["status"] == "ready"

    # 同一 event_id 幂等重放，不新增事件
    r = test_client.post(f"/api/bottle-bags/{bid}/sign-offs",
                         json={"slice_ids": ["S1", "S2"], "event_id": "so-1",
                               "confirmed_at": "2026-12-05T09:05:00+08:00", "seq": 2},
                         headers={"Authorization": hr})
    assert r.status_code == 200
    events = test_client.get(f"/api/bottle-bags/{bid}/events",
                             headers={"Authorization": ha}).json()["events"]
    assert {(e["kind"], e["event_id"]) for e in events} == {
        ("recognition", "rb-1"), ("signoff", "so-1")}

    # 交班回读
    r = test_client.get(f"/api/bottle-bags/{bid}/handoff", headers={"Authorization": hrd})
    assert r.status_code == 200
    body = r.json()
    assert body["selected_slice_ids"] and body["worst_pairing"]["pairs"]
    r = test_client.get(f"/api/bottle-bags/{uuid.uuid4()}/handoff",
                        headers={"Authorization": ha})
    assert r.status_code == 404


def test_unmatchable_bag_is_reported_not_500(client):
    test_client, tokens = client
    payload = {
        "name": f"api-halt-{uuid.uuid4().hex[:12]}",
        "bottles": [{"id": "B1", "measured": 1.0}, {"id": "B2", "measured": 2.0}],
        "slices": [{"id": "S1", "estimate": 1.0}, {"id": "S2", "estimate": 2.0}],
        "labels": {"B1": ["S1"], "B2": ["S1"]},
    }
    r = test_client.post("/api/bottle-bags", json=payload,
                         headers={"Authorization": tokens["analyst"]})
    assert r.status_code == 201, r.text
    assert r.json()["handoff"]["status"] == "halted_unmatchable"
    assert r.json()["handoff"]["worst_pairing"] is None
