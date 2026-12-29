"""Repeatable migrations for marker IDs and categories."""


_BUILTIN_CATEGORY_IDS = {"ad": 1, "cut_in": 2, "cut_out": 3}
_BUILTIN_CATEGORY_LABELS = {
    "ad": {"werbung", "advertisement", "advertising", "publicité", "publicidad", "publicidade", "διαφήμιση", "advertentie", "广告", "広告", "광고"},
    "cut_in": {"schnitt anfang", "schnitt in", "cut in", "cut-in", "inicio de corte", "início do corte", "αρχή αποσπάσματος", "begin knip", "début de coupe", "剪辑开始", "カット開始", "컷 시작"},
    "cut_out": {"schnitt ende", "schnitt out", "cut out", "cut-out", "fin de corte", "fim do corte", "τέλος αποσπάσματος", "einde knip", "fin de coupe", "剪辑结束", "カット終了", "컷 종료"},
}

def numeric_category_mapping(values, category_definitions=(), existing=None):
    """Return a stable old-ID -> positive integer mapping for category IDs.

    Keep already-numeric IDs stable. Reuse 1/2/3 for the shipped category
    aliases only when that ID is not occupied by a different named category.
    """
    values = list(dict.fromkeys(str(v) for v in values if v is not None and not isinstance(v, bool)))
    mapping = {str(k): int(v) for k, v in (existing or {}).items()}
    canonical_numeric = {v: int(v) for v in values if v.isdigit() and int(v) > 0 and str(int(v)) == v}
    numeric_used = set(canonical_numeric.values())
    numeric_used.update(mapping.values())
    for value, number in canonical_numeric.items():
        mapping.setdefault(value, number)

    labels_by_id = {}
    for item in category_definitions:
        if not isinstance(item, dict) or item.get("id") is None:
            continue
        labels_by_id.setdefault(str(item["id"]), set()).add(str(item.get("label", "")).strip().casefold())

    for alias, target in _BUILTIN_CATEGORY_IDS.items():
        if alias not in values or alias in mapping:
            continue
        occupied = labels_by_id.get(str(target), set())
        alias_labels = labels_by_id.get(alias, set())
        expected = _BUILTIN_CATEGORY_LABELS[alias]
        target_is_compatible = (not occupied or bool(occupied & expected) or bool(alias_labels & occupied))
        target_already_claimed = any(k not in (alias, str(target)) and v == target for k, v in mapping.items())
        if target_is_compatible and not target_already_claimed:
            mapping[alias] = target
            numeric_used.add(target)

    next_id = max(numeric_used | {3}) + 1
    for value in values:
        if value in mapping:
            continue
        while next_id in numeric_used or next_id in mapping.values():
            next_id += 1
        mapping[value] = next_id
        numeric_used.add(next_id)
        next_id += 1
    return mapping


def migrate_marker_kind_column(conn):
    """Transactionally rebuild markers with INTEGER kind affinity, preserving rows."""
    info = conn.execute("PRAGMA table_info(markers)").fetchall()
    kind_type = next((str(row["type"]).upper() for row in info if row["name"] == "kind"), "")
    if kind_type == "INTEGER":
        return False
    rows = conn.execute("SELECT id,room,session,kind,created_at,offset_ms,note FROM markers ORDER BY id").fetchall()
    conn.execute("DROP TABLE IF EXISTS markers_kind_v12")
    conn.execute("CREATE TABLE markers_kind_v12(id INTEGER PRIMARY KEY AUTOINCREMENT,room TEXT NOT NULL,session TEXT NOT NULL DEFAULT '',kind INTEGER NOT NULL,created_at REAL NOT NULL,offset_ms INTEGER NOT NULL DEFAULT 0,note TEXT NOT NULL DEFAULT '')")
    for row in rows:
        conn.execute("INSERT INTO markers_kind_v12(id,room,session,kind,created_at,offset_ms,note) VALUES(?,?,?,?,?,?,?)",
                     (row["id"], row["room"], row["session"], row["kind"], row["created_at"], row["offset_ms"], row["note"]))
    conn.execute("DROP TABLE markers")
    conn.execute("ALTER TABLE markers_kind_v12 RENAME TO markers")
    return True



def migrate_legacy_markers(conn):
    conn.execute("CREATE TABLE IF NOT EXISTS marker_id_migration(old_id TEXT PRIMARY KEY,new_id INTEGER NOT NULL)")
    info=conn.execute('PRAGMA table_info(markers)').fetchall()
    id_type=next((str(row['type']).upper() for row in info if row['name']=='id'),'')
    if id_type!='INTEGER':
        rows=conn.execute('SELECT id,room,session,kind,created_at,offset_ms,note FROM markers ORDER BY created_at,id').fetchall()
        numeric=[int(str(row['id'])) for row in rows if str(row['id']).isdigit()]
        first_id=max(numeric,default=0)+1
        conn.execute('DROP TABLE IF EXISTS markers_v12')
        conn.execute("CREATE TABLE markers_v12(id INTEGER PRIMARY KEY AUTOINCREMENT,room TEXT NOT NULL,session TEXT NOT NULL DEFAULT '',kind TEXT NOT NULL,created_at REAL NOT NULL,offset_ms INTEGER NOT NULL DEFAULT 0,note TEXT NOT NULL DEFAULT '')")
        for offset,row in enumerate(rows):
            new_id=first_id+offset
            old_id=str(row['id'])
            conn.execute('INSERT INTO markers_v12(id,room,session,kind,created_at,offset_ms,note) VALUES(?,?,?,?,?,?,?)',
                         (new_id,row['room'],row['session'],row['kind'],row['created_at'],row['offset_ms'],row['note']))
            conn.execute('INSERT OR REPLACE INTO marker_id_migration(old_id,new_id) VALUES(?,?)',(old_id,new_id))
        conn.execute('DROP TABLE markers')
        conn.execute('ALTER TABLE markers_v12 RENAME TO markers')
    return [(row['old_id'],str(row['new_id'])) for row in conn.execute('SELECT old_id,new_id FROM marker_id_migration')]


def rekey_marker_extras(conn,mapping):
    for old_id,new_id in mapping:
        row=conn.execute('SELECT 1 FROM marker_extra WHERE id=?',(old_id,)).fetchone()
        if not row or old_id==new_id:
            continue
        collision=conn.execute('SELECT 1 FROM marker_extra WHERE id=?',(new_id,)).fetchone()
        if collision:
            conn.execute('DELETE FROM marker_extra WHERE id=?',(old_id,))
        else:
            conn.execute('UPDATE marker_extra SET id=? WHERE id=?',(new_id,old_id))


def clear_marker_migration(conn):
    conn.execute('DELETE FROM marker_id_migration')
