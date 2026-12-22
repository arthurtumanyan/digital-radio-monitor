"""Talkgroup and radio ID lists: names, tags, categories and whether calls to a talkgroup are recorded.

Kept in talkgroups.json under ROOT_DIR, apart from settings.json because imported lists (RadioReference exports)
can hold thousands of rows. CSV import understands dsd-fme group.csv, trunk-recorder / RadioReference talkgroup
files and trunk-recorder unit tags; export writes trunk-recorder's talkgroup format and unit tags."""
import csv
import io
import json
import os
import threading

KINDS = ("talkgroups", "radio_ids")
TALKGROUP_FIELDS = ("id", "name", "description", "tag", "category", "mode", "priority", "record")
RADIO_ID_FIELDS = ("id", "name", "tag")
# Header names of the formats we import, lower case, mapped to our fields.
HEADER_MAP = {
    "decimal": "id", "dec": "id", "id": "id", "tgid": "id", "talkgroup": "id", "radio id": "id", "unit id": "id",
    "alpha tag": "name", "alpha_tag": "name", "name": "name", "name of group": "name", "alias": "name",
    "description": "description", "tag": "tag", "category": "category", "mode": "mode", "priority": "priority",
}


class ListError(ValueError):
    pass


def parse_id(value):
    """Numeric IDs as int (as call metadata stores them), anything else as a trimmed string."""
    text = str(value).strip()
    if not text:
        raise ListError("empty ID")
    return int(text) if text.isdigit() else text


def _clean(kind, item):
    fields = TALKGROUP_FIELDS if kind == "talkgroups" else RADIO_ID_FIELDS
    out = {"id": parse_id(item.get("id", ""))}
    for f in fields[1:]:
        v = item.get(f)
        if f == "record":
            out[f] = v is not False and str(v).strip().lower() not in ("false", "0", "no")
        elif f == "priority":
            try:
                out[f] = int(v) if v not in (None, "") else None
            except (TypeError, ValueError):
                out[f] = None
        else:
            out[f] = str(v).strip() if v not in (None,) else ""
    return out


def _mode_records(mode, priority):
    """dsd-fme marks blocked groups B; trunk-recorder skips talkgroups with priority -1."""
    if str(mode).strip().upper().startswith("B"):
        return False
    return priority != -1


def parse_csv(kind, text):
    """Rows of a CSV in one of the known formats as cleaned items. Raises ListError on a file it cannot read."""
    rows = [r for r in csv.reader(io.StringIO(text.lstrip("\ufeff"))) if any(c.strip() for c in r)]
    if not rows:
        return []
    first = [c.strip().lower() for c in rows[0]]
    cols = []
    has_header = any(c in HEADER_MAP for c in first)
    if has_header:
        for c in first:
            # dsd-fme writes "Mode(A- Allow; B - Block; DE - Digital Enc)" and "Tag (do not delete ...)".
            key = HEADER_MAP.get(c) or next((f for f in ("mode", "tag") if c.startswith(f)), None)
            cols.append(key if key not in cols else None)
        rows = rows[1:]
        if "id" not in cols:
            raise ListError("the header has no ID column (Decimal, DEC or ID)")
    else:
        cols = ["id", "name", "tag"]          # header-less: trunk-recorder unit tags (id,name) and the like
    items = []
    for n, row in enumerate(rows, 2 if has_header else 1):
        raw = {cols[i]: v for i, v in enumerate(row) if i < len(cols) and cols[i]}
        if not str(raw.get("id", "")).strip():
            continue
        try:
            item = _clean(kind, raw)
        except ListError as e:
            raise ListError(f"line {n}: {e}") from None
        if kind == "talkgroups":
            item["record"] = _mode_records(item["mode"], item["priority"])
            if not item["name"] and item["description"]:
                item["name"] = item["description"]
        items.append(item)
    return items


def to_csv(kind, items):
    """trunk-recorder talkgroup CSV (also read by RadioReference tools) or trunk-recorder unit tags."""
    out = io.StringIO()
    w = csv.writer(out, lineterminator="\n")
    if kind == "talkgroups":
        w.writerow(["Decimal", "Mode", "Description", "Alpha Tag", "Hex", "Category", "Tag", "Priority"])
        for t in items:
            tid = t["id"]
            prio = -1 if not t.get("record", True) else (t.get("priority") if t.get("priority") is not None else "")
            w.writerow([tid, t.get("mode") or "D", t.get("description") or t.get("name", ""), t.get("name", ""),
                        format(tid, "x") if isinstance(tid, int) else "", t.get("category", ""), t.get("tag", ""), prio])
    else:
        for r in items:
            w.writerow([r["id"], r.get("name", "")])
    return out.getvalue()


class Lists:
    """talkgroups.json, cached by file version so the runner and the server see each other's changes."""

    def __init__(self, path):
        self.path = path
        self._lock = threading.Lock()
        self._version = None
        self._data = {k: {} for k in KINDS}

    def _load(self):
        mt = self.version()
        if mt is None:
            self._version, self._data = None, {k: {} for k in KINDS}
            return
        if mt == self._version:
            return
        try:
            with open(self.path, encoding="utf-8") as f:
                raw = json.load(f)
        except (OSError, json.JSONDecodeError):
            return                               # mid-write or damaged: keep the last good copy
        data = {}
        for kind in KINDS:
            data[kind] = {}
            for item in raw.get(kind, []):
                try:
                    c = _clean(kind, item)
                except ListError:
                    continue
                data[kind][c["id"]] = c
        self._version, self._data = mt, data

    def _save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({k: list(self._data[k].values()) for k in KINDS}, f, indent=1)
        os.replace(tmp, self.path)
        self._version = self.version()

    def version(self):
        """Changes with every save: each save replaces the file (new inode), and the inode, nanosecond mtime and
        size together tell two saves apart even when they land in the same mtime tick."""
        try:
            st = os.stat(self.path)
        except OSError:
            return None
        return st.st_ino, st.st_mtime_ns, st.st_size

    def items(self, kind):
        with self._lock:
            self._load()
            return list(self._data[kind].values())

    def get(self, kind, item_id):
        with self._lock:
            self._load()
            return self._data[kind].get(item_id)

    def change(self, kind, upsert=(), delete=(), replace=False):
        """Add items, update fields of existing ones (fields left out keep their value), delete IDs, or (replace)
        swap the whole list. Returns the new count."""
        ids = [parse_id(i.get("id", "")) for i in upsert]
        with self._lock:
            self._load()
            if replace:
                self._data[kind] = {}
            cleaned = [_clean(kind, {**self._data[kind].get(i, {}), **raw, "id": i}) for i, raw in zip(ids, upsert)]
            for i in cleaned:
                self._data[kind][i["id"]] = i
            for d in delete:
                self._data[kind].pop(parse_id(d), None)
            self._save()
            return len(self._data[kind])

    def records(self, talkgroup, record_unknown=True):
        """Whether a call to this talkgroup is kept."""
        t = self.get("talkgroups", talkgroup) if talkgroup is not None else None
        if t is None:
            return bool(record_unknown)
        return t["record"]

    def annotate(self, call):
        """Names, tags and categories of a call's talkgroup and radio ID, from the current lists (not stored with
        the call, so a renamed talkgroup shows its new name on old calls too)."""
        if not call:
            return call
        out = dict(call)
        t = self.get("talkgroups", call.get("talkgroup")) if call.get("talkgroup") is not None else None
        if t:
            out["talkgroup_alias"], out["talkgroup_tag"], out["talkgroup_category"] = t["name"], t["tag"], t["category"]
        r = self.get("radio_ids", call.get("source")) if call.get("source") is not None else None
        if r:
            out["source_alias"], out["source_tag"] = r["name"], r["tag"]
        return out
