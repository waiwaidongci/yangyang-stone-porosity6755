"""残签瓶片配对与稳健交班领域逻辑测试。

运行：cd backend && python -m pytest tests/test_bottle_handoff.py -q
（纯标准库 + pytest，不依赖数据库 / Redis / numpy。）
"""
from __future__ import annotations

import itertools
import json
import random
import subprocess
import sys
from pathlib import Path

import pytest

from src.domain.bottle_handoff import (
    GATE_THRESHOLD,
    BagSession,
    Bottle,
    BottleHandoffError,
    Event,
    HandoffStatus,
    Slice,
    confirmation_key,
    order_events,
    select_group,
    solve_bag,
    worst_pairing,
)

BACKEND_DIR = Path(__file__).resolve().parents[1]
FIXTURE = BACKEND_DIR / "fixtures" / "bottle-bag-demo.json"


# ---------------------------------------------------------------------------
# 独立暴力参考实现（与被测实现互不共享算法）
# ---------------------------------------------------------------------------


def brute_force(bottles, slices, labels, threshold=3.5, pinned=()):
    """枚举所有整袋完美配对与所有片集，返回 (最优片集, 最坏MAE, 最坏配对)。

    并列破局与被测实现一致：基数最大，同基数按片表序号元组字典序最小；
    最坏配对取使所选误差和最大的配对（同值按瓶行->片列序号字典序）。
    """
    bids = [b["id"] for b in bottles]
    sids = [s["id"] for s in slices]
    n = len(bids)
    allowed = {b["id"]: {s for s in labels.get(b["id"], [])} for b in bottles}
    matchings = []

    def enumerate_matchings(i, assign, used_cols):
        if i == n:
            matchings.append(tuple(assign))
            return
        for j, sid in enumerate(sids):
            if j in used_cols or sid not in allowed[bids[i]]:
                continue
            used_cols.add(j)
            assign.append(j)
            enumerate_matchings(i + 1, assign, used_cols)
            assign.pop()
            used_cols.remove(j)

    enumerate_matchings(0, [], set())
    if not matchings:
        return None, None, None
    pin_idx = {sids.index(p) for p in pinned}
    best = None  # (cardinality, -lexkey?, chosen_tuple, worst_sum, worst_matching)
    lowest_k = max(1, len(pin_idx))
    for k in range(n, lowest_k - 1, -1):
        feasible_here = []
        for combo in itertools.combinations(range(n), k):
            chosen = set(combo)
            if not pin_idx <= chosen:
                continue
            worst_sum = -1.0
            worst_m = None
            for pm in matchings:
                total = sum(
                    abs(slices[pm[i]]["estimate"] - bottles[i]["measured"])
                    for i in range(n) if pm[i] in chosen
                )
                if total > worst_sum + 1e-12:
                    worst_sum = total
                    worst_m = pm
            if worst_sum <= threshold * k + 1e-9:
                feasible_here.append((tuple(sorted(combo)), worst_sum, worst_m))
        if feasible_here:
            feasible_here.sort(key=lambda item: item[0])
            chosen, worst_sum, worst_m = feasible_here[0]
            return (tuple(sids[i] for i in chosen),
                    worst_sum / len(chosen),
                    {bids[i]: sids[worst_m[i]] for i in range(n)})
    return (), None, None


# ---------------------------------------------------------------------------
# 手工算例（n=4，数字均可手算）
# ---------------------------------------------------------------------------

N4_BOTTLES = [
    {"id": "B1", "measured": 20.0},
    {"id": "B2", "measured": 22.0},
    {"id": "B3", "measured": 25.0},
    {"id": "B4", "measured": 30.0},
]
N4_SLICES = [
    {"id": "S1", "estimate": 20.5},
    {"id": "S2", "estimate": 23.0},
    {"id": "S3", "estimate": 26.0},
    {"id": "S4", "estimate": 33.0},
]
N4_LABELS = {
    "B1": ["S1", "S2"],
    "B2": ["S1", "S2", "S3"],
    "B3": ["S2", "S3", "S4"],
    "B4": ["S3", "S4"],
}


def test_hand_computed_initial_group():
    sel = select_group([Bottle(**b) for b in N4_BOTTLES],
                       [Slice(**s) for s in N4_SLICES], N4_LABELS, GATE_THRESHOLD)
    assert sel.status == HandoffStatus.READY
    # 唯一的最大可行组：S1/S2/S3；全 4 片最坏 MAE=16.5/4=4.125 不过门，
    # 含 S4 的三个三片组均不过门（手算 W=12.5/13.5/15 > 10.5）。
    assert sel.selected_ids == ("S1", "S2", "S3")
    assert sel.pinned_ids == ()
    wp = sel.worst
    assert wp is not None
    # 最坏配对 M2：B1-S2(3.0), B2-S1(1.5), B3-S4(8.0), B4-S3(4.0)
    assert wp.matching == {"B1": "S2", "B2": "S1", "B3": "S4", "B4": "S3"}
    assert wp.worst_sum == pytest.approx(8.5, abs=1e-9)
    assert wp.worst_mae == pytest.approx(8.5 / 3, abs=1e-9)
    assert wp.within_gate is True
    assert [p.slice_id for p in wp.selected_pairs] == ["S2", "S1", "S3"]


def test_worst_pairing_direct_and_canonical():
    wp = worst_pairing([Bottle(**b) for b in N4_BOTTLES],
                       [Slice(**s) for s in N4_SLICES], N4_LABELS,
                       ["S1", "S2", "S3"])
    assert wp.worst_mae == pytest.approx(17 / 6, abs=1e-9)  # 8.5/3
    # canonical 破局给出完整四对，按瓶表次序
    assert [p.bottle_id for p in wp.pairs] == ["B1", "B2", "B3", "B4"]
    dumped = wp.to_dict()
    assert dumped["pair_count"] == 4 and dumped["selected_count"] == 3
    json.dumps(dumped, allow_nan=False)


def test_gate_boundary_is_inclusive():
    # B1=10/B2=17，S1=13.5：S1 配任一瓶绝对误差都恰为 3.5（边界含等号）。
    bottles = [Bottle("B1", 10.0), Bottle("B2", 17.0)]
    slices = [Slice("S1", 13.5), Slice("S2", 100.0)]
    labels = {"B1": ["S1", "S2"], "B2": ["S1", "S2"]}
    wp = worst_pairing(bottles, slices, labels, ["S1"], 3.5)
    assert wp.worst_mae == pytest.approx(3.5, abs=1e-12)
    assert wp.within_gate is True
    # 门槛略紧于 3.5 时不过门
    wp2 = worst_pairing(bottles, slices, labels, ["S1"], 3.499999)
    assert wp2.within_gate is False


def test_unmatchable_bag_halts():
    bottles = [Bottle("B1", 1.0), Bottle("B2", 2.0)]
    slices = [Slice("S1", 1.0), Slice("S2", 2.0)]
    labels = {"B1": ["S1"], "B2": ["S1"]}  # 两瓶只认同一片 -> 无完美匹配
    sel = select_group(bottles, slices, labels, 3.5)
    assert sel.status == HandoffStatus.HALTED_UNMATCHABLE
    assert sel.reason_code == "perfect_matching_missing"
    assert set(sel.unmatched_bottles) == {"B1", "B2"} or len(sel.unmatched_bottles) == 1
    with pytest.raises(BottleHandoffError) as exc:
        worst_pairing(bottles, slices, labels, ["S1"])
    assert exc.value.code == "unmatchable_bag"


def test_size_mismatch_rejected():
    spec = {"bottles": [{"id": "B1", "measured": 1.0}, {"id": "B2", "measured": 2.0}],
            "slices": [{"id": "S1", "estimate": 1.0}],
            "labels": {"B1": ["S1"], "B2": ["S1"]}}
    with pytest.raises(BottleHandoffError) as exc:
        BagSession(spec)
    assert exc.value.code == "bag_size_mismatch"


def test_unknown_candidate_and_pinned():
    spec = {"bottles": N4_BOTTLES, "slices": N4_SLICES,
            "labels": {**N4_LABELS, "B1": ["S1", "S9"]}}
    with pytest.raises(BottleHandoffError) as exc:
        BagSession(spec)
    assert exc.value.code == "unknown_candidate_slice"
    # 签收/钉选了袋内不存在的片号也要显式报错
    with pytest.raises(BottleHandoffError) as exc2:
        select_group([Bottle(**b) for b in N4_BOTTLES],
                     [Slice(**s) for s in N4_SLICES], N4_LABELS, pinned=["NOPE"])
    assert exc2.value.code == "unknown_pinned_slice"


# ---------------------------------------------------------------------------
# 已签收片钉住、基数让位（n=6 手工场景，5 -> 4，最坏 MAE 恰为 3.4）
# ---------------------------------------------------------------------------

N6_BOTTLES = [
    {"id": "B-01", "measured": 19.7},
    {"id": "B-02", "measured": 29.3},
    {"id": "B-03", "measured": 17.5},
    {"id": "B-04", "measured": 25.8},
    {"id": "B-05", "measured": 33.3},
    {"id": "B-06", "measured": 26.1},
]
N6_SLICES = [
    {"id": "P-01", "estimate": 34.3},
    {"id": "P-02", "estimate": 31.7},
    {"id": "P-03", "estimate": 23.3},
    {"id": "P-04", "estimate": 25.9},
    {"id": "P-05", "estimate": 25.0},
    {"id": "P-06", "estimate": 23.9},
]
N6_LABELS = {
    "B-01": ["P-03"],
    "B-02": ["P-04"],
    "B-03": ["P-05", "P-06"],
    "B-04": ["P-02", "P-05", "P-06"],
    "B-05": ["P-01", "P-02", "P-03", "P-06"],
    "B-06": ["P-02"],
}


def test_signoff_pin_forces_smaller_group():
    B = [Bottle(**b) for b in N6_BOTTLES]
    S = [Slice(**s) for s in N6_SLICES]
    initial = select_group(B, S, N6_LABELS, 3.5)
    assert initial.selected_ids == ("P-01", "P-03", "P-04", "P-05", "P-06")  # 5 片，排除 P-02
    # 签收 P-02（在宽标签图下它被强制配 B-06，误差 5.6）后，最大含钉组只有 4 片
    pinned = select_group(B, S, N6_LABELS, 3.5, pinned=["P-02"])
    assert pinned.status == HandoffStatus.READY
    assert pinned.selected_ids == ("P-01", "P-02", "P-03", "P-04")
    assert pinned.pinned_ids == ("P-02",)
    assert pinned.worst.worst_mae == pytest.approx(3.4, abs=1e-9)  # 13.6/4
    assert pinned.worst.matching == {
        "B-01": "P-03", "B-02": "P-04", "B-03": "P-05",
        "B-04": "P-06", "B-05": "P-01", "B-06": "P-02",
    }
    # 与独立暴力参考一致
    bf_ids, bf_mae, bf_match = brute_force(N6_BOTTLES, N6_SLICES, N6_LABELS, 3.5, ["P-02"])
    assert bf_ids == pinned.selected_ids
    assert bf_mae == pytest.approx(pinned.worst.worst_mae, abs=1e-9)
    assert bf_match == pinned.worst.matching
    # 不存在更大的含 P-02 可行组
    bf_all = brute_force(N6_BOTTLES, N6_SLICES, N6_LABELS, 3.5, ["P-02"])
    assert len(bf_all[0]) == 4


# ---------------------------------------------------------------------------
# 事件并发排序、晚到收窄、重放版本
# ---------------------------------------------------------------------------

def test_event_ordering_by_confirmation_not_arrival():
    events_arrival_scrambled = [
        {"kind": "signoff", "slice_ids": ["P-02"],
         "confirmed_at": "2026-12-05T09:05:00+08:00", "seq": 2, "event_id": "SO"},
        {"kind": "recognition", "bottle_id": "B-03", "candidates": ["P-05"],
         "confirmed_at": "2026-12-05T09:02:00+08:00", "seq": 1, "event_id": "RB"},
    ]
    session = BagSession({"bag_id": "t", "threshold": 3.5,
                          "bottles": N6_BOTTLES, "slices": N6_SLICES,
                          "labels": N6_LABELS, "events": events_arrival_scrambled})
    view = session.handoff()
    assert [e["event_id"] for e in view["events"]] == ["RB", "SO"]
    assert [e["confirmation_order"] for e in view["events"]] == [1, 2]
    # 版本按确认先后生成：v2 是认瓶收窄后，v3 是签收加钉后
    assert [v["after_event_id"] for v in view["versions"]] == [None, "RB", "SO"]
    assert view["candidate_labels"]["B-03"] == ["P-05"]  # 晚到记录把范围收窄
    assert view["pinned_slice_ids"] == ["P-02"]
    assert view["status"] == "ready"
    assert json.dumps(view, ensure_ascii=False, allow_nan=False)  # JSON 安全


def test_arrival_order_does_not_change_final_state():
    base = {"bag_id": "t", "threshold": 3.5, "bottles": N4_BOTTLES,
            "slices": N4_SLICES, "labels": N4_LABELS}
    e1 = [
        {"kind": "signoff", "slice_ids": ["S1"], "confirmed_at": 3, "event_id": "so"},
        {"kind": "recognition", "bottle_id": "B4", "candidates": ["S4"],
         "confirmed_at": 2, "event_id": "rb"},
    ]
    e2 = list(reversed(e1))
    h1 = BagSession({**base, "events": e1}).handoff()
    h2 = BagSession({**base, "events": e2}).handoff()
    assert h1["selected_slice_ids"] == h2["selected_slice_ids"]
    assert h1["worst_pairing"]["matching"] == h2["worst_pairing"]["matching"]
    assert [v["after_event_id"] for v in h1["versions"]] == \
           [v["after_event_id"] for v in h2["versions"]] == [None, "rb", "so"]


def test_recognition_intersection_is_monotone_narrowing():
    session = BagSession({"bag_id": "t", "bottles": N4_BOTTLES, "slices": N4_SLICES,
                          "labels": N4_LABELS})
    session.add_recognition("B1", ["S2", "S1"], confirmed_at=1)  # 与当前 {S1,S2} 交
    assert session.labels["B1"] == ("S2", "S1")  # 按记录次序保留交集
    session.add_recognition("B1", ["S2"], confirmed_at=2)
    assert session.labels["B1"] == ("S2",)
    # 收窄到配不齐 -> 停交状态
    session.add_recognition("B2", ["S1"], confirmed_at=3)
    session.add_recognition("B3", ["S2"], confirmed_at=4)
    session.add_recognition("B4", ["S3"], confirmed_at=5)
    h = session.handoff()
    assert h["status"] == HandoffStatus.HALTED_UNMATCHABLE.value
    assert h["worst_pairing"] is None


def test_signoff_persists_across_reselect():
    session = BagSession({"bag_id": "t", "bottles": N6_BOTTLES, "slices": N6_SLICES,
                          "labels": N6_LABELS})
    session.add_signoff(["P-02"], confirmed_at=1)
    assert session.versions[-1].selected_ids == ("P-01", "P-02", "P-03", "P-04")
    # 再次重挑不丢钉
    again = session.reselect()
    assert "P-02" in again.selected_ids
    assert session.handoff()["pinned_slice_ids"] == ["P-02"]


def test_confirmation_key_variants():
    assert confirmation_key(12) == 12.0
    assert confirmation_key("2026-12-05T09:02:00+08:00") > 0
    assert confirmation_key("2026-12-05T01:02:00Z") == pytest.approx(
        confirmation_key("2026-12-05T09:02:00+08:00"), abs=1)
    assert confirmation_key(None) is None
    with pytest.raises(BottleHandoffError):
        confirmation_key("not-a-time")


def test_order_events_stable_ties():
    events = [Event(kind="signoff", confirmed_at=1, arrival=0),
              Event(kind="recognition", confirmed_at=1, seq=1, arrival=1),
              Event(kind="recognition", confirmed_at=1, seq=0, arrival=2)]
    ordered = order_events(events)
    # 同时间：显式 seq 按序号（seq=0 的 arrival2 最先，seq=1 的 arrival1 次之），
    # 无 seq 的事件按到达次序垫底（arrival0）。
    assert [e.arrival for e in ordered] == [2, 1, 0]
    # 不同确认时间严格按时间排，与到达无关
    later = Event(kind="signoff", confirmed_at=5, arrival=0)
    earlier = Event(kind="recognition", confirmed_at=2, arrival=9)
    assert [e.confirmed_at for e in order_events([later, earlier])] == [2, 5]


# ---------------------------------------------------------------------------
# 夹具黄金场景 + CLI
# ---------------------------------------------------------------------------


def test_demo_fixture_golden_and_bruteforce():
    spec = json.loads(FIXTURE.read_text(encoding="utf-8"))
    result = solve_bag(spec)
    assert result["status"] == "ready"
    assert result["selected_slice_ids"] == ["P-01", "P-02", "P-03", "P-04", "P-06"]
    assert result["pinned_slice_ids"] == ["P-02"]
    wp = result["worst_pairing"]
    assert wp["worst_mae"] == pytest.approx(3.1, abs=1e-9)  # 15.5/5
    assert wp["within_gate"] is True
    assert wp["matching"] == {
        "B-01": "P-03", "B-02": "P-04", "B-03": "P-05",
        "B-04": "P-06", "B-05": "P-01", "B-06": "P-02",
    }
    # 确认先后：RB(09:02) 先于 SO(09:05)，尽管 SO 在数组中先到达
    assert [e["event_id"] for e in result["events"]] == ["RB-0702", "SO-0701"]
    # 独立暴力复核最终图（B-03 已收窄）+ 钉 P-02
    final_labels = dict(N6_LABELS)
    final_labels["B-03"] = ["P-05"]
    bf_ids, bf_mae, bf_match = brute_force(N6_BOTTLES, N6_SLICES, final_labels, 3.5, ["P-02"])
    assert list(bf_ids) == result["selected_slice_ids"]
    assert bf_mae == pytest.approx(wp["worst_mae"], abs=1e-9)
    assert bf_match == wp["matching"]


def test_cli_on_fixture(tmp_path):
    out = tmp_path / "result.json"
    proc = subprocess.run(
        [sys.executable, "-m", "src.domain.bottle_handoff",
         "--input", str(FIXTURE), "--output", str(out)],
        cwd=str(BACKEND_DIR), capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["status"] == "ready"
    assert payload["selected_slice_ids"]


# ---------------------------------------------------------------------------
# 随机实例：被测精确求解器与暴力参考一致（含最坏配对值）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("seed", range(40))
def test_random_instances_match_bruteforce(seed):
    rng = random.Random(9000 + seed)
    n = rng.choice([2, 3, 4, 5])
    bids = [f"B{i}" for i in range(n)]
    sids = [f"S{i}" for i in range(n)]
    bottles = [{"id": b, "measured": round(rng.uniform(10, 40), 2)} for b in bids]
    slices = [{"id": s, "estimate": round(rng.uniform(10, 40), 2)} for s in sids]
    # 先放一个随机完美匹配保证可配，再随机加边
    perm = list(range(n))
    rng.shuffle(perm)
    labels = {b: {sids[j]} for b, j in zip(bids, perm)}
    for b in bids:
        for s in sids:
            if rng.random() < 0.5:
                labels[b].add(s)
    labels = {b: sorted(v, key=sids.index) for b, v in labels.items()}
    pins = ()
    if rng.random() < 0.5:
        pins = (rng.choice(sids),)
    T = rng.choice([3.0, 3.5, 4.0, 5.0])

    sel = select_group([Bottle(**b) for b in bottles], [Slice(**s) for s in slices],
                      labels, T, pinned=pins)
    bf_ids, bf_mae, bf_match = brute_force(bottles, slices, labels, T, pins)
    if bf_ids is None:
        assert sel.status == HandoffStatus.HALTED_UNMATCHABLE
        return
    if not bf_ids:  # 无可行片组
        assert sel.status == HandoffStatus.NO_ROBUST_GROUP
        return
    assert sel.status == HandoffStatus.READY
    assert sel.selected_ids == bf_ids
    assert sel.worst.worst_mae == pytest.approx(bf_mae, abs=1e-8)
    assert sel.worst.matching == bf_match
    # 所选组确实过门，且基数是最大的
    assert sel.worst.within_gate
    assert len(sel.selected_ids) == len(bf_ids)
