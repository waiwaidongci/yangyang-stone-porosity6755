"""残签瓶片配对与稳健交班（纯标准库领域逻辑，不做 I/O）。

班次交接口径（中文规则 → 本模块实现）：

1. 饱水瓶的泡花残签只认得出每瓶若干个可能的片号 → ``Bottle`` / ``Slice``
   与 ``labels`` 构成瓶-片候选二分图（边 = 残签可能）。
2. 整袋按残签一瓶配一片，配不齐（候选图没有覆盖全部瓶/片的完美匹配）就停交
   → ``perfect_matching`` / ``select_group`` 返回 ``halted_unmatchable``。
3. 挑片数最多的一组交班：在满足稳健误差门槛的前提下求最大基数所选片集
   → ``select_group``（``status='ready'``，按片表次序确定性并列破局）。
4. 整袋无论怎么配，这些片的堆叠估值对瓶上实测值的平均绝对误差都不得超过
   3.5（含边界）→ 对每个候选片集，在全部整袋完美配对上取最大 MAE
   （``worst_pairing``，最大权完美匹配 + 确定性 canonical 破局），
   门槛常量 ``GATE_THRESHOLD = 3.5`` 与 ``src.domain.decision.RULE`` 对齐。
5. 签收与辨认瓶签并发时按确认先后算 → ``Event.confirmed_at`` 归一化为可排序
   键，``BagSession.ingest`` 按 ``(确认时间, 确认序号, 到达次序)`` 重放事件。
6. 晚到的认瓶记录缩小配对范围（候选集只交不并），重挑时已签收的片永久保留
   在 ``pinned`` 中，即使因此少交几片 → 识别事件做交集收窄；签收事件加钉；
   每次重挑都在 ``pinned ⊆ selected`` 约束下求最大组。
7. 交班岗回读所选片号和最坏那次配对 → ``BagSession.handoff`` 返回
   ``selected_slice_ids`` 与 ``worst_pairing``（完整最坏配对、所选片配对、
   最坏 MAE、是否过门）。

堆叠模型逐片的估计值由调用方（获批 run 的发布产物
``artifact.records[*].estimated_porosity_pct``）填入 ``Slice.estimate``；
瓶上实测值填入 ``Bottle.measured``。本模块不引入 numpy/sklearn 依赖，
与 ``src.domain.algorithm`` 的纯函数风格一致，便于在最小测试环境直接运行。
"""
from __future__ import annotations

import itertools
import math
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from enum import StrEnum
from typing import Any, Iterable, Sequence

#: 交班 MAE 门槛，与 src.domain.decision.RULE["threshold"] 保持一致。
GATE_THRESHOLD = 3.5
#: 浮点边界比较容差（误差和通常在百量级，浮点噪声约 1e-12）。
GATE_EPS = 1e-9
#: 候选图中不存在的边在最大权匹配里的惩罚（任何合法完美匹配的目标值 >= 0）。
FORBIDDEN_WEIGHT = -1e12


class HandoffStatus(StrEnum):
    READY = "ready"                       # 已选出过门的最大片组
    HALTED_UNMATCHABLE = "halted_unmatchable"  # 整袋配不齐，停交
    NO_ROBUST_GROUP = "no_robust_group"   # 含已签收片在内没有满足 3.5 的组


class EventKind(StrEnum):
    RECOGNITION = "recognition"   # 认瓶记录：收窄某瓶候选片号
    SIGN_OFF = "signoff"          # 签收：钉住已交片


class BottleHandoffError(ValueError):
    """领域规则冲突；``code`` 与 HTTP 解耦，由路由层映射为 4xx。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------------------
# 数据对象
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Bottle:
    id: str
    measured: float  # 瓶上实测值


@dataclass(frozen=True)
class Slice:
    id: str
    estimate: float  # 获批堆叠模型对该片的估值


@dataclass(frozen=True)
class Event:
    """一条按确认时间排序的班内事件。

    ``confirmed_at`` 可为数值（单调确认序号或 epoch 秒）、ISO 时间字符串或
    ``datetime``；``seq`` 是确认系统给出的同刻次序；``arrival`` 是进入本
    会话的次序，仅作最后兜底破局。
    """

    kind: EventKind
    confirmed_at: Any = None
    seq: int | None = None
    arrival: int = 0
    event_id: str | None = None
    bottle_id: str | None = None
    candidates: tuple[str, ...] = ()
    slice_ids: tuple[str, ...] = ()

    @classmethod
    def from_dict(cls, raw: dict[str, Any], arrival: int = 0) -> "Event":
        kind = raw.get("kind") or raw.get("type")
        if kind not in (EventKind.RECOGNITION, EventKind.SIGN_OFF):
            raise BottleHandoffError("invalid_event_kind", f"未知事件类型: {kind!r}")
        if kind == EventKind.RECOGNITION:
            bottle_id = raw.get("bottle_id") or raw.get("bottle")
            candidates = raw.get("candidates") or raw.get("candidate_slice_ids") or raw.get("slice_ids") or []
            if not bottle_id:
                raise BottleHandoffError("event_field_missing", "认瓶记录缺少 bottle_id。")
            if not isinstance(candidates, (list, tuple)) or not candidates:
                raise BottleHandoffError("event_field_missing", "认瓶记录需要非空 candidates。")
            return cls(
                kind=EventKind.RECOGNITION,
                confirmed_at=raw.get("confirmed_at"),
                seq=raw.get("seq"),
                arrival=arrival,
                event_id=raw.get("event_id"),
                bottle_id=str(bottle_id),
                candidates=tuple(str(x) for x in candidates),
            )
        slice_ids = raw.get("slice_ids") or raw.get("slices") or raw.get("ids") or []
        if not isinstance(slice_ids, (list, tuple)) or not slice_ids:
            raise BottleHandoffError("event_field_missing", "签收记录需要非空 slice_ids。")
        return cls(
            kind=EventKind.SIGN_OFF,
            confirmed_at=raw.get("confirmed_at"),
            seq=raw.get("seq"),
            arrival=arrival,
            event_id=raw.get("event_id"),
            slice_ids=tuple(str(x) for x in slice_ids),
        )


@dataclass(frozen=True)
class Pair:
    bottle_id: str
    slice_id: str
    abs_error: float

    def to_dict(self) -> dict[str, Any]:
        return {"bottle_id": self.bottle_id, "slice_id": self.slice_id,
                "abs_error": round(self.abs_error, 9)}


@dataclass(frozen=True)
class WorstPairing:
    """最坏那次整袋配对（对所选片集使 MAE 最大的完美匹配）。"""

    pairs: tuple[Pair, ...]                 # 完整配对，按瓶表次序
    selected_pairs: tuple[Pair, ...]       # 其中属于所选片集的配对
    matching: dict[str, str]                # bottle_id -> slice_id
    worst_sum: float                        # 所选片绝对误差之和
    worst_mae: float                        # worst_sum / len(selected)
    threshold: float
    within_gate: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "pairs": [p.to_dict() for p in self.pairs],
            "selected_pairs": [p.to_dict() for p in self.selected_pairs],
            "matching": dict(self.matching),
            "worst_sum": round(self.worst_sum, 9),
            "worst_mae": round(self.worst_mae, 9),
            "threshold": self.threshold,
            "within_gate": self.within_gate,
            "pair_count": len(self.pairs),
            "selected_count": len(self.selected_pairs),
        }


@dataclass(frozen=True)
class Selection:
    status: HandoffStatus
    threshold: float
    selected_ids: tuple[str, ...] = ()
    pinned_ids: tuple[str, ...] = ()
    worst: WorstPairing | None = None
    reason_code: str | None = None
    reason: str | None = None
    unmatched_bottles: tuple[str, ...] = ()
    version: int = 0
    after_event_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status.value if isinstance(self.status, HandoffStatus) else self.status,
            "threshold": self.threshold,
            "selected_slice_ids": list(self.selected_ids),
            "selected_count": len(self.selected_ids),
            "pinned_slice_ids": list(self.pinned_ids),
            "worst_pairing": self.worst.to_dict() if self.worst else None,
            "reason_code": self.reason_code,
            "reason": self.reason,
            "unmatched_bottles": list(self.unmatched_bottles),
            "version": self.version,
            "after_event_id": self.after_event_id,
        }


# ---------------------------------------------------------------------------
# 时间排序键
# ---------------------------------------------------------------------------


def confirmation_key(value: Any) -> float | None:
    """把确认时间归一为可比较的浮点（epoch 秒或单调序号）。"""
    if value is None:
        return None
    if isinstance(value, bool):
        return float(value)
    if isinstance(value, (int, float)):
        number = float(value)
        if not math.isfinite(number):
            raise BottleHandoffError("invalid_confirmed_at", "确认时间必须是有限数值。")
        return number
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.timestamp()
    text = str(value).strip()
    if not text:
        return None
    try:
        return float(text)  # 允许 "09:00" 之外的纯数字序号
    except ValueError:
        pass
    candidate = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError as error:
        raise BottleHandoffError("invalid_confirmed_at", f"无法解析确认时间: {text!r}") from error
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def order_events(events: Sequence[Event]) -> list[Event]:
    """按确认先后线性化并发事件。

    排序键：确认时间（可解析为数值）→ 同刻时显式 ``seq`` 优先（按序号）→
    无 seq 的事件按到达次序兜底 → 最终到达次序稳定破局。未带确认时间的事件
    统一排在带时间戳事件之后，按到达次序排列。
    """

    def key(event: Event) -> tuple[int, float, int, int, int]:
        moment = confirmation_key(event.confirmed_at)
        if moment is None:
            return (1, 0.0, 1, event.arrival, event.arrival)
        if event.seq is not None:
            return (0, moment, 0, event.seq, event.arrival)
        return (0, moment, 1, event.arrival, event.arrival)

    return sorted(events, key=key)


# ---------------------------------------------------------------------------
# 候选二分图与完美匹配
# ---------------------------------------------------------------------------


def _label_map(labels: dict[str, Sequence[str]], bottle_ids: Sequence[str],
               slice_ids: Sequence[str]) -> dict[str, tuple[str, ...]]:
    slice_set = set(slice_ids)
    normalized: dict[str, tuple[str, ...]] = {}
    for bottle_id in bottle_ids:
        candidates = tuple(labels.get(bottle_id, ()) or ())
        unknown = [s for s in candidates if s not in slice_set]
        if unknown:
            raise BottleHandoffError(
                "unknown_candidate_slice",
                f"瓶 {bottle_id} 的候选片号不存在: {', '.join(unknown)}。",
            )
        # 去重并保持给定次序。
        seen: set[str] = set()
        deduped = tuple(s for s in candidates if not (s in seen or seen.add(s)))
        normalized[bottle_id] = deduped
    return normalized


def maximum_matching(bottle_ids: Sequence[str], slice_ids: Sequence[str],
                     labels: dict[str, Sequence[str]]) -> tuple[dict[str, str], tuple[str, ...]]:
    """Kuhn 增广路求最大基数匹配；返回 (bottle->slice, 未匹配瓶)。"""
    adjacency = {b: [s for s in labels.get(b, ()) if s in set(slice_ids)] for b in bottle_ids}
    match_slice: dict[str, str] = {}  # slice -> bottle

    def augment(bottle: str, visited: set[str]) -> bool:
        for slice_id in adjacency[bottle]:
            if slice_id in visited:
                continue
            visited.add(slice_id)
            owner = match_slice.get(slice_id)
            if owner is None or augment(owner, visited):
                match_slice[slice_id] = bottle
                return True
        return False

    for bottle in bottle_ids:
        augment(bottle, set())
    matching = {b: s for s, b in match_slice.items()}
    unmatched = tuple(b for b in bottle_ids if b not in matching)
    return matching, unmatched


def has_perfect_matching(bottle_ids: Sequence[str], slice_ids: Sequence[str],
                        labels: dict[str, Sequence[str]]) -> bool:
    if len(bottle_ids) != len(slice_ids) or not bottle_ids:
        return False
    _, unmatched = maximum_matching(bottle_ids, slice_ids, labels)
    return not unmatched


# ---------------------------------------------------------------------------
# 最大权完美匹配与最坏配对（Hungarian + 确定性 canonical 破局）
# ---------------------------------------------------------------------------


def _max_assignment(weights: Sequence[Sequence[float]]) -> tuple[float, list[int]]:
    """方阵最大权分配，返回 (最大权值, 每行选中的列)。O(n^3) Hungarian。"""
    n = len(weights)
    if n == 0:
        return 0.0, []
    cost = [[-float(w) for w in row] for row in weights]  # 最大权 -> 最小代价
    u = [0.0] * (n + 1)
    v = [0.0] * (n + 1)
    p = [0] * (n + 1)   # p[j] = 匹配到列 j 的行
    way = [0] * (n + 1)
    inf = math.inf
    for i in range(1, n + 1):
        p[0] = i
        j0 = 0
        minv = [inf] * (n + 1)
        used = [False] * (n + 1)
        while True:
            used[j0] = True
            i0 = p[j0]
            delta = inf
            j1 = 0
            row_cost = cost[i0 - 1]
            for j in range(1, n + 1):
                if not used[j]:
                    cur = row_cost[j - 1] - u[i0] - v[j]
                    if cur < minv[j]:
                        minv[j] = cur
                        way[j] = j0
                    if minv[j] < delta:
                        delta = minv[j]
                        j1 = j
            for j in range(n + 1):
                if used[j]:
                    u[p[j]] += delta
                    v[j] -= delta
                else:
                    minv[j] -= delta
            j0 = j1
            if p[j0] == 0:
                break
        while True:
            j1 = way[j0]
            p[j0] = p[j1]
            j0 = j1
            if j0 == 0:
                break
    assignment = [-1] * n
    for j in range(1, n + 1):
        if p[j] != 0:
            assignment[p[j] - 1] = j - 1
    total = math.fsum(weights[i][assignment[i]] for i in range(n))
    return total, assignment


def _weight_matrix(bottles: Sequence[Bottle], slices: Sequence[Slice],
                   labels: dict[str, Sequence[str]], selected: set[str]) -> list[list[float]]:
    slice_by_id = {s.id: s for s in slices}
    allowed = {b.id: set(labels.get(b.id, ())) for b in bottles}
    matrix: list[list[float]] = []
    for bottle in bottles:
        row: list[float] = []
        for slice_ in slices:
            if slice_.id not in allowed[bottle.id]:
                row.append(FORBIDDEN_WEIGHT)
            elif slice_.id in selected:
                row.append(abs(slice_.estimate - bottle.measured))
            else:
                row.append(0.0)
        matrix.append(row)
    return matrix


def _canonical_assignment(weights: Sequence[Sequence[float]]) -> list[int]:
    """在所有达到最大权值的分配中，取行序（瓶表次序）上列序号字典序最小者。

    逐行固定：对当前行按列序尝试，若“已固定前缀权值 + 强制本行到该列 +
    剩余子问题最优”达到全局最优值（浮点容差内），即选定该列。
    """
    n = len(weights)
    optimum, _ = _max_assignment(weights)
    assignment = [-1] * n
    used_cols: set[int] = set()
    prefix_sum = 0.0
    tol = GATE_EPS * max(1.0, abs(optimum))
    for i in range(n):
        chosen_col = -1
        for j in range(n):
            if j in used_cols:
                continue
            remaining_rows = list(range(i + 1, n))
            remaining_cols = [c for c in range(n) if c not in used_cols and c != j]
            if remaining_rows:
                sub = [[weights[r][c] for c in remaining_cols] for r in remaining_rows]
                sub_total, _ = _max_assignment(sub)
            else:
                sub_total = 0.0
            candidate_total = prefix_sum + weights[i][j] + sub_total
            if candidate_total >= optimum - tol:
                chosen_col = j
                break
        if chosen_col == -1:  # 理论上不会发生（optimum 分配必可逐行固定）
            _, fallback = _max_assignment(weights)
            return fallback
        assignment[i] = chosen_col
        used_cols.add(chosen_col)
        prefix_sum += weights[i][chosen_col]
    return assignment


def worst_pairing(bottles: Sequence[Bottle], slices: Sequence[Slice],
                  labels: dict[str, Sequence[str]], selected_ids: Sequence[str],
                  threshold: float = GATE_THRESHOLD) -> WorstPairing:
    """计算所选片集在整袋全部完美配对中的最坏配对。

    权重矩阵对“所选片 × 允许边”取绝对误差，其余允许边权 0，禁止边重罚；
    最大权完美匹配即最坏配对。结果配对在最优解中按瓶/片表次序确定性破局。
    """
    selected = tuple(selected_ids)
    if not selected:
        raise BottleHandoffError("empty_selection", "所选片集不能为空。")
    slice_ids = [s.id for s in slices]
    bottle_ids = [b.id for b in bottles]
    unknown = [s for s in selected if s not in set(slice_ids)]
    if unknown:
        raise BottleHandoffError("unknown_slice", f"所选片号不存在: {', '.join(unknown)}。")
    if len(bottle_ids) != len(slice_ids):
        raise BottleHandoffError("bag_size_mismatch", "整袋瓶数与片数必须相同才能一瓶配一片。")
    labels = _label_map(labels, bottle_ids, slice_ids)
    if not has_perfect_matching(bottle_ids, slice_ids, labels):
        raise BottleHandoffError("unmatchable_bag", "候选标签图不存在整袋完美匹配。")

    weights = _weight_matrix(bottles, slices, labels, set(selected))
    assignment = _canonical_assignment(weights)
    slice_by_id = {s.id: s for s in slices}
    bottle_by_id = {b.id: b for b in bottles}
    pairs: list[Pair] = []
    for i, col in enumerate(assignment):
        bottle = bottles[i]
        slice_ = slices[col]
        pairs.append(Pair(bottle.id, slice_.id,
                          abs(slice_.estimate - bottle.measured)))
    selected_set = set(selected)
    selected_pairs = tuple(p for p in pairs if p.slice_id in selected_set)
    worst_sum = math.fsum(p.abs_error for p in selected_pairs)
    worst_mae = worst_sum / len(selected_pairs)
    return WorstPairing(
        pairs=tuple(pairs),
        selected_pairs=selected_pairs,
        matching={p.bottle_id: p.slice_id for p in pairs},
        worst_sum=worst_sum,
        worst_mae=worst_mae,
        threshold=float(threshold),
        within_gate=worst_mae <= float(threshold) + GATE_EPS,
    )


# ---------------------------------------------------------------------------
# 最大基数稳健片组选择（精确枚举，小规模交班袋）
# ---------------------------------------------------------------------------


def _gate_holds(worst_sum: float, count: int, threshold: float) -> bool:
    return worst_sum <= threshold * count + GATE_EPS


def select_group(bottles: Sequence[Bottle], slices: Sequence[Slice],
                 labels: dict[str, Sequence[str]], threshold: float = GATE_THRESHOLD,
                 pinned: Sequence[str] = (), version: int = 0,
                 after_event_id: str | None = None) -> Selection:
    """求满足稳健 MAE 门槛且包含全部已签收片的最大基数片组。

    枚举子集（按基数从大到小、同基数按片表序号字典序），第一个过门的即为
    答案；``pinned`` 中的片必须包含。候选图无完美匹配时返回
    ``halted_unmatchable``；任何含钉片的组都不过门时返回
    ``no_robust_group``。
    """
    bottle_ids = [b.id for b in bottles]
    slice_ids = [s.id for s in slices]
    threshold = float(threshold)
    if not math.isfinite(threshold) or threshold <= 0:
        raise BottleHandoffError("invalid_threshold", "误差门槛必须是正数。")
    labels = _label_map(labels, bottle_ids, slice_ids)

    if len(bottle_ids) != len(slice_ids) or not bottle_ids:
        return Selection(
            status=HandoffStatus.HALTED_UNMATCHABLE, threshold=threshold,
            reason_code="bag_size_mismatch",
            reason="整袋瓶数与片数不一致，无法一瓶配一片。", version=version,
            after_event_id=after_event_id,
        )
    _, unmatched = maximum_matching(bottle_ids, slice_ids, labels)
    if unmatched:
        return Selection(
            status=HandoffStatus.HALTED_UNMATCHABLE, threshold=threshold,
            reason_code="perfect_matching_missing",
            reason="残签候选范围配不齐整袋（存在瓶无法获得不重复片号），按规停交。",
            unmatched_bottles=unmatched, version=version,
            after_event_id=after_event_id,
        )

    pinned_ids = tuple(dict.fromkeys(pinned))
    pinned_index = sorted(i for i, sid in enumerate(slice_ids) if sid in set(pinned_ids))
    unknown_pins = [p for p in pinned_ids if p not in set(slice_ids)]
    if unknown_pins:
        raise BottleHandoffError("unknown_pinned_slice",
                                 f"已签收片号不在袋内: {', '.join(unknown_pins)}。")
    pinned_set = set(pinned_index)
    free_index = [i for i in range(len(slice_ids)) if i not in pinned_set]

    weights_cache: dict[frozenset[int], list[list[float]]] = {}

    def worst_sum_for(index_set: frozenset[int]) -> float:
        key = frozenset(index_set)
        if key not in weights_cache:
            selected_ids = [slice_ids[i] for i in sorted(key)]
            weights_cache[key] = _weight_matrix(bottles, slices, labels, set(selected_ids))
        weights = weights_cache[key]
        value, _ = _max_assignment(weights)
        return value

    n = len(slice_ids)
    pinned_count = len(pinned_index)
    # 片组至少含一片；基数从 n 向下扫描；同基数内取片表序号元组字典序最小者。
    lowest_cardinality = max(1, pinned_count)
    for cardinality in range(n, lowest_cardinality - 1, -1):
        extra_count = cardinality - pinned_count
        if extra_count < 0 or extra_count > len(free_index):
            continue
        candidates: list[tuple[int, ...]] = []
        for extra in itertools.combinations(free_index, extra_count):
            chosen = tuple(sorted(pinned_index + list(extra)))
            candidates.append(chosen)
        candidates.sort()  # 确定性并列破局：片表序号字典序最小
        for chosen in candidates:
            count = len(chosen)
            worst_sum = worst_sum_for(frozenset(chosen))
            if _gate_holds(worst_sum, count, threshold):
                selected_ids = tuple(slice_ids[i] for i in chosen)
                worst = worst_pairing(bottles, slices, labels, selected_ids, threshold)
                return Selection(
                    status=HandoffStatus.READY, threshold=threshold,
                    selected_ids=selected_ids, pinned_ids=pinned_ids,
                    worst=worst, version=version, after_event_id=after_event_id,
                )
    return Selection(
        status=HandoffStatus.NO_ROBUST_GROUP, threshold=threshold,
        pinned_ids=pinned_ids, reason_code="robust_gate_unmet",
        reason="在 3.5 误差限下，包含已签收片的任何片组都无法保证所有配对的 MAE 达标。",
        version=version, after_event_id=after_event_id,
    )


# ---------------------------------------------------------------------------
# 事件驱动的交班会话（并发按确认先后、晚到收窄、签收加钉、可回读）
# ---------------------------------------------------------------------------


class BagSession:
    """一次整袋交班的纯内存状态机；可从完整事件日志确定性重放。"""

    def __init__(self, spec: dict[str, Any]):
        self.bag_id = str(spec.get("bag_id") or spec.get("id") or "bag")
        self.name = spec.get("name")
        self.threshold = float(spec.get("threshold", GATE_THRESHOLD))
        self.bottles = [Bottle(id=str(b["id"]), measured=float(b["measured"]))
                        for b in spec.get("bottles", [])]
        self.slices = [Slice(id=str(s["id"]), estimate=float(s["estimate"]))
                       for s in spec.get("slices", [])]
        if not self.bottles or not self.slices:
            raise BottleHandoffError("empty_bag", "整袋必须包含瓶与片。")
        if len(self.bottles) != len(self.slices):
            raise BottleHandoffError("bag_size_mismatch", "整袋瓶数与片数必须相同。")
        for item in (*self.bottles, *self.slices):
            if not math.isfinite(item.measured if isinstance(item, Bottle) else item.estimate):
                raise BottleHandoffError("invalid_reading", "实测值与估值必须是有限数值。")
        self.bottle_ids = [b.id for b in self.bottles]
        self.slice_ids = [s.id for s in self.slices]
        raw_labels = spec.get("labels", {}) or {}
        self.initial_labels = _label_map(raw_labels, self.bottle_ids, self.slice_ids)
        self.raw_events: list[Event] = []
        self.ordered_events: list[Event] = []
        self.versions: list[Selection] = []
        self.labels: dict[str, tuple[str, ...]] = dict(self.initial_labels)
        self.pinned: tuple[str, ...] = ()
        if spec.get("events"):
            self.ingest(spec["events"])
        else:
            self._recompute(version=1)

    # -- 事件接入 ---------------------------------------------------------

    def ingest(self, raw_events: Iterable[dict[str, Any] | Event]) -> list[Selection]:
        """接收一批事件（可乱序到达），按确认先后重放并生成逐版选择。"""
        events: list[Event] = []
        for arrival, raw in enumerate(raw_events):
            if isinstance(raw, Event):
                events.append(replace(raw, arrival=raw.arrival or arrival))
            else:
                events.append(Event.from_dict(raw, arrival=arrival))
        self.raw_events = events
        return self._replay()

    def add_recognition(self, bottle_id: str, candidates: Sequence[str],
                        confirmed_at: Any = None, seq: int | None = None,
                        event_id: str | None = None) -> Selection:
        event = Event(kind=EventKind.RECOGNITION, confirmed_at=confirmed_at, seq=seq,
                      arrival=len(self.raw_events), event_id=event_id,
                      bottle_id=bottle_id, candidates=tuple(candidates))
        self.raw_events.append(event)
        self._replay()
        return self.versions[-1]

    def add_signoff(self, slice_ids: Sequence[str], confirmed_at: Any = None,
                    seq: int | None = None, event_id: str | None = None) -> Selection:
        event = Event(kind=EventKind.SIGN_OFF, confirmed_at=confirmed_at, seq=seq,
                      arrival=len(self.raw_events), event_id=event_id,
                      slice_ids=tuple(slice_ids))
        self.raw_events.append(event)
        self._replay()
        return self.versions[-1]

    # -- 重放与重挑 -------------------------------------------------------

    def _apply(self, event: Event, labels: dict[str, tuple[str, ...]],
               pinned: set[str]) -> None:
        if event.kind == EventKind.RECOGNITION:
            assert event.bottle_id is not None
            if event.bottle_id not in set(self.bottle_ids):
                raise BottleHandoffError("bottle_missing",
                                         f"认瓶记录指向不在袋内的瓶: {event.bottle_id}。")
            reported = tuple(event.candidates)
            unknown = [s for s in reported if s not in set(self.slice_ids)]
            if unknown:
                raise BottleHandoffError("unknown_candidate_slice",
                                         f"认瓶记录含不存在的片号: {', '.join(unknown)}。")
            current = set(labels[event.bottle_id])
            narrowed = tuple(s for s in reported if s in current)
            labels[event.bottle_id] = narrowed
        else:
            for slice_id in event.slice_ids:
                if slice_id not in set(self.slice_ids):
                    raise BottleHandoffError("slice_missing",
                                            f"签收片号不在袋内: {slice_id}。")
                pinned.add(slice_id)

    def _replay(self) -> list[Selection]:
        labels = {b: tuple(cands) for b, cands in self.initial_labels.items()}
        pinned: set[str] = set()
        ordered = order_events(self.raw_events)
        self.ordered_events = ordered
        self.versions = [self._recompute(labels, pinned, version=1)]
        for index, event in enumerate(ordered, start=2):
            self._apply(event, labels, pinned)
            self.versions.append(self._recompute(
                labels, pinned, version=index, after_event_id=event.event_id))
        self.labels = labels
        self.pinned = tuple(dict.fromkeys(s for s in self.slice_ids if s in pinned))
        return self.versions

    def _recompute(self, labels: dict[str, tuple[str, ...]] | None = None,
                   pinned: set[str] | None = None, version: int = 1,
                   after_event_id: str | None = None) -> Selection:
        return select_group(
            self.bottles, self.slices,
            labels if labels is not None else self.labels,
            threshold=self.threshold,
            pinned=tuple(pinned if pinned is not None else self.pinned),
            version=version, after_event_id=after_event_id,
        )

    def reselect(self) -> Selection:
        """按当前已重放状态再算一次（确定性，不新增版本）。"""
        self._replay()
        return self.versions[-1]

    # -- 回读 -------------------------------------------------------------

    def event_view(self) -> list[dict[str, Any]]:
        return [
            {
                "kind": e.kind.value if isinstance(e.kind, EventKind) else e.kind,
                "event_id": e.event_id,
                "confirmed_at": e.confirmed_at.isoformat()
                if isinstance(e.confirmed_at, datetime) else e.confirmed_at,
                "seq": e.seq,
                "arrival": e.arrival,
                "bottle_id": e.bottle_id,
                "candidates": list(e.candidates),
                "slice_ids": list(e.slice_ids),
                "confirmation_order": index + 1,
            }
            for index, e in enumerate(self.ordered_events)
        ]

    def handoff(self) -> dict[str, Any]:
        """交班岗回读载荷：所选片号 + 最坏那次配对 + 全过程版本。"""
        latest = self.versions[-1] if self.versions else self._recompute()
        return {
            "bag_id": self.bag_id,
            "name": self.name,
            "threshold": self.threshold,
            "status": latest.status.value if isinstance(latest.status, HandoffStatus) else latest.status,
            "selected_slice_ids": list(latest.selected_ids),
            "selected_count": len(latest.selected_ids),
            "pinned_slice_ids": list(self.pinned),
            "candidate_labels": {b: list(self.labels[b]) for b in self.bottle_ids},
            "worst_pairing": latest.worst.to_dict() if latest.worst else None,
            "reason_code": latest.reason_code,
            "reason": latest.reason,
            "unmatched_bottles": list(latest.unmatched_bottles),
            "version": latest.version,
            "versions": [
                {
                    "version": v.version,
                    "after_event_id": v.after_event_id,
                    "status": v.status.value if isinstance(v.status, HandoffStatus) else v.status,
                    "selected_slice_ids": list(v.selected_ids),
                    "pinned_slice_ids": list(v.pinned_ids),
                    "worst_mae": round(v.worst.worst_mae, 9) if v.worst else None,
                    "within_gate": v.worst.within_gate if v.worst else None,
                }
                for v in self.versions
            ],
            "events": self.event_view(),
        }


def solve_bag(spec: dict[str, Any]) -> dict[str, Any]:
    """字典进、字典出的高层入口（CLI / 夹具 / 服务层共用）。"""
    return BagSession(spec).handoff()


# ---------------------------------------------------------------------------
# 命令行：python -m src.domain.bottle_handoff --input bag.json [--output out.json]
# ---------------------------------------------------------------------------


def _main(argv: Sequence[str] | None = None) -> int:
    import argparse
    import json
    from pathlib import Path

    parser = argparse.ArgumentParser(description="残签瓶片配对与稳健交班求解器")
    parser.add_argument("--input", "-i", type=Path, help="整袋规格 JSON 路径（缺省读 stdin）")
    parser.add_argument("--output", "-o", type=Path, help="结果 JSON 写出路径（缺省打印 stdout）")
    args = parser.parse_args(argv)

    if args.input is not None:
        spec = json.loads(args.input.read_text(encoding="utf-8"))
    else:
        spec = json.loads(__import__("sys").stdin.read())
    result = solve_bag(spec)
    text = json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False)
    if args.output is not None:
        args.output.write_text(text + "\n", encoding="utf-8")
    else:
        print(text)
    return 0 if result["status"] == HandoffStatus.READY.value else 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(_main())
