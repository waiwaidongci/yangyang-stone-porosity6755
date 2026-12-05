-- 残签瓶片配对交班：交班袋、班内事件（认瓶记录/签收）、逐版选择快照。
-- 领域算法在 backend/src/domain/bottle_handoff.py（纯函数）；本表只持久化
-- 输入事件与每次处置后的回读快照，读路径一律由事件日志确定性重放。

CREATE TABLE bottle_bags (
    id uuid PRIMARY KEY,
    name text NOT NULL UNIQUE CHECK (char_length(btrim(name)) BETWEEN 3 AND 120),
    threshold numeric(6,2) NOT NULL DEFAULT 3.5 CHECK (threshold > 0 AND threshold <= 100),
    status text NOT NULL DEFAULT 'open'
        CHECK (status IN ('open', 'ready', 'halted_unmatchable', 'no_robust_group')),
    spec jsonb NOT NULL CHECK (jsonb_typeof(spec) = 'object'),
    created_by uuid REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE bottle_events (
    id uuid PRIMARY KEY,
    bag_id uuid NOT NULL REFERENCES bottle_bags(id) ON DELETE CASCADE,
    kind text NOT NULL CHECK (kind IN ('recognition', 'signoff')),
    event_id text,
    bottle_id text,
    slice_ids jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(slice_ids) = 'array'),
    candidates jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(candidates) = 'array'),
    confirmed_at timestamptz,
    seq bigint CHECK (seq IS NULL OR seq >= 1),
    payload jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(payload) = 'object'),
    actor_id uuid REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (bag_id, event_id)
);
CREATE INDEX bottle_events_bag_order ON bottle_events (bag_id, confirmed_at, seq, created_at, id);
CREATE INDEX bottle_events_bag_kind ON bottle_events (bag_id, kind, created_at);

CREATE TABLE bottle_selection_versions (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    bag_id uuid NOT NULL REFERENCES bottle_bags(id) ON DELETE CASCADE,
    version integer NOT NULL CHECK (version >= 1),
    status text NOT NULL CHECK (status IN ('ready', 'halted_unmatchable', 'no_robust_group')),
    selected_ids jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(selected_ids) = 'array'),
    pinned_ids jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(pinned_ids) = 'array'),
    worst_mae numeric(12,6),
    worst_sum numeric(12,6),
    threshold numeric(6,2) NOT NULL,
    worst_pairing jsonb,
    handoff jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(handoff) = 'object'),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (bag_id, version)
);
CREATE INDEX bottle_versions_bag ON bottle_selection_versions (bag_id, version DESC);
