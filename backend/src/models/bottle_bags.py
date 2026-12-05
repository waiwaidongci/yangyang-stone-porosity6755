"""残签瓶片交班袋的 SQL 存取（与 models/runs.py 同样的薄封装风格）。"""
from uuid import uuid4

from psycopg.types.json import Jsonb

BAG_SUMMARY = (
    "id, name, threshold, status, created_by, created_at, updated_at"
)


def insert_bag(conn, name, threshold, spec, actor_id):
    return conn.execute(
        f"""INSERT INTO bottle_bags(id, name, threshold, status, spec, created_by)
            VALUES (%s, %s, %s, 'open', %s, %s)
            ON CONFLICT(name) DO NOTHING
            RETURNING {BAG_SUMMARY}""",
        (uuid4(), name, threshold, Jsonb(spec), actor_id),
    ).fetchone()


def by_name(conn, name):
    return conn.execute(
        f"SELECT {BAG_SUMMARY}, spec FROM bottle_bags WHERE name=%s", (name,)
    ).fetchone()


def retrieve(conn, bag_id, lock=False):
    statement = f"SELECT {BAG_SUMMARY}, spec FROM bottle_bags WHERE id=%s"
    if lock:
        statement += " FOR UPDATE"
    return conn.execute(statement, (bag_id,)).fetchone()


def latest(conn, limit, offset):
    return conn.execute(
        """SELECT b.id, b.name, b.threshold, b.status, b.created_by,
                  b.created_at, b.updated_at,
                  v.version,
                  jsonb_array_length(COALESCE(v.selected_ids, '[]'::jsonb)) AS selected_count
           FROM bottle_bags b
           LEFT JOIN LATERAL (
               SELECT version, selected_ids FROM bottle_selection_versions
               WHERE bag_id = b.id ORDER BY version DESC LIMIT 1
           ) v ON true
           ORDER BY b.created_at DESC, b.id DESC
           LIMIT %s OFFSET %s""",
        (limit, offset),
    ).fetchall()


def update_status(conn, bag_id, status):
    conn.execute(
        "UPDATE bottle_bags SET status=%s, updated_at=now() WHERE id=%s",
        (status, bag_id),
    )


def find_event(conn, bag_id, event_id):
    if not event_id:
        return None
    return conn.execute(
        "SELECT * FROM bottle_events WHERE bag_id=%s AND event_id=%s",
        (bag_id, event_id),
    ).fetchone()


def insert_event(conn, bag_id, kind, data, actor_id):
    """data 为 schemas.bottle_handoff.RecognitionInput/SignOffInput 的 dump。"""
    return conn.execute(
        """INSERT INTO bottle_events
               (id, bag_id, kind, event_id, bottle_id, slice_ids, candidates,
                confirmed_at, seq, payload, actor_id)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
           RETURNING id, bag_id, kind, event_id, confirmed_at, seq, created_at""",
        (
            uuid4(),
            bag_id,
            kind,
            data.get("event_id"),
            data.get("bottle_id"),
            Jsonb(data.get("slice_ids", []) or []),
            Jsonb(data.get("candidates", []) or []),
            data.get("confirmed_at"),
            data.get("seq"),
            Jsonb({"note": data.get("note")} if data.get("note") else {}),
            actor_id,
        ),
    ).fetchone()


def list_events(conn, bag_id):
    """按到达顺序取回事件；领域层再按确认时间重排。"""
    return conn.execute(
        """SELECT id, kind, event_id, bottle_id, slice_ids, candidates,
                  confirmed_at, seq, payload, created_at
           FROM bottle_events WHERE bag_id=%s
           ORDER BY created_at, id""",
        (bag_id,),
    ).fetchall()


def next_version(conn, bag_id):
    return conn.execute(
        "SELECT COALESCE(MAX(version), 0) + 1 AS version "
        "FROM bottle_selection_versions WHERE bag_id=%s",
        (bag_id,),
    ).fetchone()["version"]


def insert_version(conn, bag_id, handoff):
    worst = handoff.get("worst_pairing") or None
    version = next_version(conn, bag_id)
    conn.execute(
        """INSERT INTO bottle_selection_versions
               (bag_id, version, status, selected_ids, pinned_ids,
                worst_mae, worst_sum, threshold, worst_pairing, handoff)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
        (
            bag_id,
            version,
            handoff["status"],
            Jsonb(handoff.get("selected_slice_ids", [])),
            Jsonb(handoff.get("pinned_slice_ids", [])),
            worst["worst_mae"] if worst else None,
            worst["worst_sum"] if worst else None,
            handoff.get("threshold", 3.5),
            Jsonb(worst) if worst is not None else None,
            Jsonb(handoff),
        ),
    )
    return version


def latest_version(conn, bag_id):
    return conn.execute(
        "SELECT version, status, created_at FROM bottle_selection_versions "
        "WHERE bag_id=%s ORDER BY version DESC LIMIT 1",
        (bag_id,),
    ).fetchone()
