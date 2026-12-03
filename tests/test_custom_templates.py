import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from forms import store
from forms.dictation import labeled_values, voice_values
from forms.exports import export
from forms.realtime import apply_call, instructions, session_tools


class CustomTemplateTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        env = patch.dict(os.environ, FORM_DATABASE=str(Path(temp.name) / "templates.sqlite"))
        env.start()
        self.addCleanup(env.stop)
        store.initialize()
        self.body = {"title": "访客登记表", "fields": [
            {"label": "访客姓名", "type": "text", "required": True},
            {"label": "来访时刻", "type": "time_or_period", "required": False}]}

    def test_validation_and_version_conflict(self):
        for body in [
            {"title": "差旅申请", "fields": self.body["fields"]}, {"title": "  ", "fields": []},
            {**self.body, "fields": self.body["fields"] * 2},
            {**self.body, "fields": [{"label": "备注", "type": "unknown"}]},
            {**self.body, "fields": [{"label": "备注", "type": "text", "required": "false"}]}
        ]:
            with self.subTest(body=body), self.assertRaises(store.DraftError):
                store.save_template(body)
        first = store.save_template(self.body)
        with self.assertRaises(store.DraftError):
            store.save_template(self.body)
        second = store.save_template({"title": "活动访客登记", "fields": first["fields"][::-1]}, first["id"])
        self.assertEqual(second["version"], 2)
        self.assertEqual(second["fields"][0]["id"], first["fields"][1]["id"])
        self.assertEqual(store.save_template(second, second["id"]), second)
        with self.assertRaises(store.DraftError):
            store.save_template(self.body, first["id"])
        self.assertEqual([t for t in store.available_templates() if t.get("custom")], [second])

    def test_custom_voice_history_and_exports_after_revising_template(self):
        original = store.save_template(self.body)
        tid = original["id"]
        draft = store.create()
        did = draft["draftId"]
        choices = store.available_templates()
        self.assertIn(tid, session_tools(choices)[0]["function"]["parameters"]["properties"]["templateId"]["enum"])
        self.assertIn("访客登记表", instructions(draft, choices))
        self.assertEqual(labeled_values(tid, "错了，访客姓名是王五"), {"field_1": "王五"})
        values = voice_values(tid, {"field_2": "12月8日下午两点"}, {})
        self.assertEqual(values, {"field_2": "14:00"})
        with self.assertRaises(store.DraftError):
            store.mutate(did, 0, store.submit)
        d = apply_call(did, 0, {"name":"update_form_fields", "call_id":"select", "arguments":json.dumps(
            {"templateId": tid, "changes": [{"field":"field_1","value":"王五"},{"field":"field_2","value":"下午两点"}]})})
        store.mutate(did, d["revision"], lambda cur: store.save_named(cur, "访客存档", {}))
        row, = store.list_saved("访客存档")
        new = store.save_template({"title": "访客新版", "fields": [{"label": "到访人数", "type":"integer"}]}, tid)
        store.initialize()
        snap = store.get_snapshot(did, row["savedRevision"])
        self.assertEqual(row["templateTitle"], original["title"])
        self.assertEqual(snap["template"], original)
        self.assertEqual(store.create(new["id"])["values"], {new["fields"][0]["id"]: None})
        self.assertEqual(json.loads(export(snap, "json")[0])["values"], {"field_1":"王五", "field_2":"14:00"})
        html = export(snap, "html")[0].decode()
        for item in ["访客登记表", "访客姓名", "王五", "14:00"]:
            self.assertIn(item, html)
        self.assertTrue(export(snap, "pdf")[0].startswith(b"%PDF"))
        store.mutate(did, snap["revision"], store.submit)

    def test_delete_family_keeps_existing_forms_and_releases_name(self):
        first = store.save_template(self.body)
        draft = store.create(first["id"])
        saved = store.mutate(draft["draftId"], 0, lambda d: store.save_named(d, "访客存档", {"field_1":"王五"}))
        latest = store.save_template({**first, "title":"访客新版"}, first["id"])
        with self.assertRaises(store.DraftError) as stale:
            store.delete_template(first["id"])
        self.assertEqual(stale.exception.status, 409)
        self.assertIn(latest, store.available_templates())

        store.delete_template(latest["id"])
        store.delete_template(latest["id"])
        store.initialize()
        self.assertEqual(store.available_templates(), list(store.TEMPLATES.values()))
        blank = store.create()
        for tid in [first["id"], latest["id"]]:
            with self.assertRaises(store.DraftError) as deleted:
                store.create(tid)
            self.assertEqual(deleted.exception.status, 410)
            with self.assertRaises(store.DraftError):
                apply_call(blank["draftId"], 0, {"name":"update_form_fields", "call_id":"stale",
                          "arguments":json.dumps({"templateId":tid, "changes":[]})})
        self.assertIsNone(store.get(blank["draftId"])["templateId"])
        with self.assertRaises(store.DraftError):
            store.save_template(latest, latest["id"])
        with self.assertRaises(store.DraftError):
            store.delete_template("leave_request")
        with self.assertRaises(store.DraftError):
            store.delete_template("custom_missing")

        snap = store.get_snapshot(saved["draftId"], saved["savedRevision"])
        self.assertEqual(store.list_saved("访客存档")[0]["draftId"], saved["draftId"])
        self.assertIn("王五", export(snap, "html")[0].decode())
        self.assertEqual(json.loads(export(snap, "json")[0])["template"],
                         {key: value for key, value in first.items() if key != "version"})
        self.assertTrue(export(snap, "pdf")[0].startswith(b"%PDF"))
        edited = store.mutate(saved["draftId"], saved["revision"],
                              lambda d: store.change(d, first["id"], {"field_1":"李四"}, "manual"))
        self.assertEqual(edited["values"]["field_1"], "李四")
        replacement = store.save_template({**self.body, "title":latest["title"]})
        self.assertNotEqual(replacement["family"], first["family"])
        store.delete_template(latest["id"])
        self.assertIn(replacement, store.available_templates())
