"""Schema validation, atomic draft updates and export snapshots."""
import json
import os
import re
import sqlite3
import unicodedata
from contextlib import contextmanager
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parent.parent
CATALOG = json.loads((ROOT / "forms/templates.json").read_text(encoding="utf-8"))
TEMPLATES = {template["id"]: template for template in CATALOG["templates"]}
FIELD_TYPES = {"text": "短文本", "multiline": "长文本", "date": "日期", "time_or_period": "时间或时段",
               "integer": "非负整数", "money": "金额（元）"}
DAY_PERIODS = ("凌晨", "早晨", "上午", "中午", "下午", "傍晚", "晚上")


class DraftError(ValueError):
    def __init__(self, message, status=422):
        super().__init__(message)
        self.status = status


def template_definition(template, *, for_new_draft=False):
    if not isinstance(template, str):
        return None
    if template in TEMPLATES:
        return TEMPLATES[template]
    if not template.startswith("custom_"):
        return None
    with connection() as db:
        row = db.execute("""SELECT t.body, deleted.family FROM custom_templates t
                            LEFT JOIN deleted_template_families deleted ON deleted.family=t.family
                            WHERE t.id=?""", (template,)).fetchone()
    if row and for_new_draft and row[1] is not None:
        raise DraftError("这个模板已删除，请选择其他表单类型。", 410)
    return json.loads(row[0]) if row else None


def fields(template):
    definition = template_definition(template)
    return definition["fields"] if definition else []


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@contextmanager
def connection(write=False):
    path = Path(os.environ.get("FORM_DATABASE", ROOT / ".local/drafts.sqlite3"))
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    try:
        if write:
            conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.commit()
    finally:
        conn.close()


def initialize():
    with connection() as db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS drafts (id TEXT PRIMARY KEY, body TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS snapshots (
                id TEXT, revision INTEGER, body TEXT NOT NULL, PRIMARY KEY (id, revision));
            CREATE TABLE IF NOT EXISTS calls (
                draft TEXT, id TEXT, result TEXT, PRIMARY KEY (draft, id));
            CREATE TABLE IF NOT EXISTS saved_forms (
                id TEXT PRIMARY KEY, revision INTEGER NOT NULL, saved_at TEXT NOT NULL, body TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS custom_templates (
                id TEXT PRIMARY KEY, family TEXT NOT NULL, version INTEGER NOT NULL, body TEXT NOT NULL,
                UNIQUE(family, version));
            CREATE TABLE IF NOT EXISTS deleted_template_families (family TEXT PRIMARY KEY);
            CREATE INDEX IF NOT EXISTS drafts_saved_at ON drafts(json_extract(body, '$.savedAt') DESC)
                WHERE json_extract(body, '$.savedAt') IS NOT NULL;
            INSERT OR IGNORE INTO saved_forms (id, revision, saved_at, body)
                SELECT d.id, s.revision, json_extract(d.body, '$.savedAt'), s.body
                FROM drafts d JOIN snapshots s ON s.id=d.id AND s.revision=json_extract(d.body, '$.savedRevision')
                WHERE json_extract(d.body, '$.savedAt') IS NOT NULL;
        """)


def available_templates(db=None):
    if db is None:
        with connection() as db:
            return available_templates(db)
    rows = db.execute("""SELECT t.body FROM custom_templates t
        WHERE NOT EXISTS (SELECT 1 FROM custom_templates newer
                          WHERE newer.family=t.family AND newer.version>t.version)
          AND NOT EXISTS (SELECT 1 FROM deleted_template_families deleted WHERE deleted.family=t.family)
        ORDER BY t.rowid""")
    return [*TEMPLATES.values(), *(json.loads(row[0]) for row in rows)]


def template_text(value, label, limit):
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= limit or not value.strip().isprintable():
        raise DraftError(f"请输入 1 至 {limit} 个字符的单行{label}。")
    return value.strip()


def comparable_name(value):
    return unicodedata.normalize("NFKC", value).casefold()


def save_template(body, previous_id=None):
    title = template_text(body.get("title"), "模板名称", 60)
    rows = body.get("fields")
    if not isinstance(rows, list) or not 1 <= len(rows) <= 50:
        raise DraftError("每张模板可设置 1 至 50 个字段。")
    with connection(True) as db:
        current = available_templates(db)
        previous = None
        if previous_id is not None:
            previous = next((t for t in current if t.get("custom") and t["id"] == previous_id), None)
            if previous is None:
                raise DraftError("模板已变更，请重新打开后再编辑。", 409)
        reserved = {comparable_name(n) for t in current if t != previous
                    for n in (t["title"], t.get("shortTitle", t["title"]))}
        if comparable_name(title) in reserved | {"自动识别", "我的模板"}:
            raise DraftError("这个模板名称已被使用，请换一个名称。", 409)
        previous_ids = {f["id"] for f in previous["fields"]} if previous else set()
        next_number = max((int(k.split("_")[1]) for k in previous_ids), default=0) + 1
        definitions, names, used_ids = [], set(), set()
        for row in rows:
            if not isinstance(row, dict):
                raise DraftError("字段定义格式无效。")
            label = template_text(row.get("label"), "字段名称", 40)
            key = comparable_name(label)
            if key in names:
                raise DraftError(f"字段名称“{label}”重复，请分别命名。")
            kind, required = row.get("type"), row.get("required", False)
            if not isinstance(kind, str) or kind not in FIELD_TYPES or not isinstance(required, bool):
                raise DraftError(f"请核对“{label}”的类型和必填设置。")
            field_id = row.get("id")
            if field_id is None:
                field_id = f"field_{next_number}"
                next_number += 1
            elif not isinstance(field_id, str) or field_id not in previous_ids or field_id in used_ids:
                raise DraftError("字段标识无效，请重新打开模板。")
            definitions.append(dict(id=field_id, label=label, type=kind, required=required))
            names.add(key)
            used_ids.add(field_id)
        if previous and previous["title"] == title and previous["fields"] == definitions:
            return previous
        template_id = "custom_" + uuid4().hex
        family = previous["family"] if previous else template_id
        version = previous["version"] + 1 if previous else 1
        result = dict(id=template_id, title=title, fields=definitions, custom=True, family=family, version=version)
        db.execute("INSERT INTO custom_templates VALUES (?,?,?,?)",
                   (template_id, family, version, json.dumps(result, ensure_ascii=False)))
        return result


def delete_template(template_id):
    if template_id in TEMPLATES:
        raise DraftError("只能删除自定义模板。", 403)
    with connection(True) as db:
        latest = db.execute("""SELECT id, family FROM custom_templates
                               WHERE family=(SELECT family FROM custom_templates WHERE id=?)
                               ORDER BY version DESC LIMIT 1""", (template_id,)).fetchone()
        if not latest:
            raise DraftError("找不到这个自定义模板。", 404)
        if latest[0] != template_id:
            raise DraftError("模板已变更，请重新打开并核对后再删除。", 409)
        db.execute("INSERT OR IGNORE INTO deleted_template_families (family) VALUES (?)", (latest[1],))


def snapshot(draft):
    result = {k: draft[k] for k in ("draftId", "schemaVersion", "templateId", "revision", "status", "values")}
    if "name" in draft:
        result["name"] = draft["name"]
    if "template" in draft:
        result["template"] = draft["template"]
    return result


def save(db, draft):
    db.execute("INSERT OR REPLACE INTO drafts VALUES (?,?)",
               (draft["draftId"], json.dumps(draft, ensure_ascii=False)))
    record = (draft["draftId"], draft["revision"], json.dumps(snapshot(draft), ensure_ascii=False))
    db.execute("INSERT INTO snapshots VALUES (?,?,?)", record)
    if draft.get("savedRevision") == draft["revision"]:
        db.execute("INSERT OR REPLACE INTO saved_forms (id, revision, body, saved_at) VALUES (?,?,?,?)",
                   (*record, draft["savedAt"]))


def get(draft_id, db=None):
    if db is None:
        with connection() as db:
            return get(draft_id, db)
    row = db.execute("SELECT body FROM drafts WHERE id=?", (draft_id,)).fetchone()
    if not row:
        raise DraftError("这张草稿不存在。", 404)
    return json.loads(row[0])


def get_snapshot(draft_id, revision):
    with connection() as db:
        row = db.execute("""SELECT body FROM snapshots WHERE id=?1 AND revision=?2
                            UNION ALL SELECT body FROM saved_forms WHERE id=?1 AND revision=?2 LIMIT 1""",
                         (draft_id, revision)).fetchone()
    if not row:
        raise DraftError("找不到这条表单记录。", 404)
    return json.loads(row[0])


def list_saved(query=""):
    with connection() as db:
        db.row_factory = sqlite3.Row
        rows = db.execute("""
            SELECT s.id AS draftId, json_extract(s.body, '$.name') AS name,
                   json_extract(s.body, '$.templateId') AS templateId,
                   json_extract(s.body, '$.template.title') AS templateTitle,
                   s.revision AS savedRevision, s.saved_at AS savedAt, d.id IS NOT NULL AS hasDraft
            FROM saved_forms s LEFT JOIN drafts d ON d.id=s.id
            WHERE instr(lower(json_extract(s.body, '$.name')), lower(?)) > 0
            ORDER BY s.saved_at DESC, s.id
        """, (query.strip(),))
        return [dict(row) for row in rows]


def delete_draft(draft_id):
    with connection(True) as db:
        db.execute("DELETE FROM calls WHERE draft=?", (draft_id,))
        db.execute("DELETE FROM snapshots WHERE id=?", (draft_id,))
        db.execute("DELETE FROM drafts WHERE id=?", (draft_id,))


def delete_saved(draft_id, revision):
    with connection(True) as db:
        saved = db.execute("SELECT revision FROM saved_forms WHERE id=?", (draft_id,)).fetchone()
        if not saved:
            return
        if saved[0] != revision:
            raise DraftError("这条记录已重新保存，请刷新列表后再删除。", 409)
        db.execute("DELETE FROM saved_forms WHERE id=?", (draft_id,))
        if db.execute("SELECT 1 FROM drafts WHERE id=?", (draft_id,)).fetchone():
            draft = get(draft_id, db)
            draft.pop("savedRevision", None)
            draft.pop("savedAt", None)
            draft["revision"] += 1
            save(db, draft)
            return draft


def save_named(draft, name, updates):
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 80 or not name.strip().isprintable():
        raise DraftError("请输入 1 至 80 个字符的单行表单名称。")
    name = name.strip()
    if not draft["templateId"]:
        raise DraftError("请先确定要保存的表单类型。")
    history_size = len(draft["history"])
    change(draft, draft["templateId"], updates, "manual", clear_pending=False)
    if (len(draft["history"]) == history_size and draft.get("name") == name
            and draft.get("savedRevision") == draft["revision"]):
        return
    draft["name"] = name
    draft["savedAt"] = datetime.now(timezone.utc).isoformat(timespec="microseconds")
    draft["savedRevision"] = draft["revision"] + 1


def bind(draft, template):
    if draft["templateId"] and draft["templateId"] != template:
        raise DraftError("当前草稿已绑定模板，请新建草稿后再切换。")
    if draft["templateId"] is None:
        definition = template_definition(template, for_new_draft=True)
        if not definition:
            raise DraftError("请选择列表中的表单类型。")
        draft["templateId"] = template
        draft["values"] = {field["id"]: None for field in definition["fields"]}
        if definition.get("custom"):
            draft["template"] = definition


def create(template=None):
    draft = dict(draftId=uuid4().hex, schemaVersion=CATALOG["schemaVersion"], templateId=None,
                 revision=0, status="draft", values={}, history=[], pending=None)
    with connection(True) as db:
        if template is not None:
            bind(draft, template)
        save(db, draft)
    return draft


def normalize(field, value):
    label, kind = field["label"], field["type"]
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if kind in ("text", "multiline"):
        if not isinstance(value, str) or len(value) > 20000:
            raise DraftError(f"请为“{label}”提供不超过 20000 字的文字。")
        return value.strip()
    if kind == "date":
        try:
            value = date.fromisoformat(value).isoformat()
        except (ValueError, TypeError):
            raise DraftError(f"请提供“{label}”的完整有效日期。")
        return value
    if kind == "time_or_period":
        text = str(value).strip()
        text = {"早上": "早晨", "晚间": "晚上", "夜间": "晚上"}.get(text, text)
        if text == "全天" or text in DAY_PERIODS:
            return text
        clock = re.fullmatch(r"([0-9]{1,2})[:：]([0-9]{2})", text)
        if clock and int(clock[1]) < 24 and int(clock[2]) < 60:
            return f"{int(clock[1]):02}:{clock[2]}"
        raise DraftError(f"“{label}”可填上午、下午等时段，或 14:30 这样的时间。")
    try:
        number = Decimal(str(value))
        if not number.is_finite() or not 0 <= number <= 999999999999:
            raise ValueError()
        if kind == "integer" and number == number.to_integral_value():
            return int(number)
        if kind == "money" and number == number.quantize(Decimal("0.01")):
            return float(number)
    except (ValueError, InvalidOperation):
        pass
    unit = "非负整数" if kind == "integer" else "最多两位小数的非负金额"
    raise DraftError(f"“{label}”需要填写{unit}。")


def change(draft, template, updates, source, clear_pending=True):
    if not isinstance(updates, dict):
        raise DraftError("字段更新格式无效。")
    bind(draft, template)
    definitions = {f["id"]: f for f in fields(template)}
    changes = []
    for key, raw in updates.items():
        if key not in definitions:
            raise DraftError("所选表单没有该字段。")
        value = normalize(definitions[key], raw)
        old = draft["values"][key]
        if value != old:
            changes.append({"field": key, "before": old, "after": value})
            draft["values"][key] = value
    start, end = (draft["values"].get(k) for k in ("start_date", "end_date"))
    if start and end and end < start:
        raise DraftError("结束日期须等于或晚于开始日期。")
    if template == "leave_request" and start and start == end:
        first, last = (draft["values"][k] for k in ("start_time", "end_time"))
        if first and last:
            reversed_clock = ":" in first and ":" in last and first > last
            reversed_period = first in DAY_PERIODS and last in DAY_PERIODS and DAY_PERIODS.index(first) > DAY_PERIODS.index(last)
            if reversed_clock or reversed_period:
                raise DraftError("同一天内，结束时间须等于或晚于开始时间。")
    if changes:
        draft["status"] = "draft"
        draft["history"].append(dict(revision=draft["revision"] + 1, source=source, at=now(), changes=changes))
    if clear_pending:
        draft["pending"] = None


def undo(draft, target):
    history = draft["history"]
    undone = {r.get("undoOf") for r in history}
    active = [r for r in history if r["source"] != "undo" and r["revision"] not in undone]
    candidates = active
    if target is not None:
        candidates = [r for r in candidates if r["revision"] == target]
    if not candidates:
        raise DraftError("没有可以撤销的修改。")
    record = candidates[-1]
    keys = {c["field"] for c in record["changes"]}
    later = (r for r in active if r["revision"] > record["revision"])
    if any(keys.intersection(c["field"] for c in r["changes"]) for r in later):
        raise DraftError("这些字段后来又被修改，请先撤销较新的修改。", 409)
    change(draft, draft["templateId"], {c["field"]: c["before"] for c in record["changes"]}, "undo")
    draft["history"][-1]["undoOf"] = record["revision"]


def mutate(draft_id, base, operation, call_id=None):
    with connection(True) as db:
        draft = get(draft_id, db)
        if call_id and db.execute("SELECT 1 FROM calls WHERE draft=? AND id=?", (draft_id, call_id)).fetchone():
            return draft
        if type(base) is not int or base != draft["revision"]:
            raise DraftError("草稿已有更新。请核对页面，再重复本次修改。", 409)
        before = json.dumps(draft, ensure_ascii=False)
        operation(draft)
        if json.dumps(draft, ensure_ascii=False) != before:
            draft["revision"] += 1
            save(db, draft)
        if call_id:
            db.execute("INSERT INTO calls VALUES (?,?,?)", (draft_id, call_id, str(draft["revision"])))
        return draft


def submit(draft):
    if not draft["templateId"]:
        raise DraftError("请先确定表单类型。")
    missing = [f["label"] for f in fields(draft["templateId"])
               if f["required"] and draft["values"][f["id"]] is None]
    if missing:
        raise DraftError("请补充" + "、".join(missing) + "。")
    if draft["pending"]:
        raise DraftError("请先回答待确认的问题。")
    draft["status"] = "submitted"
