import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import unquote

from forms import store
from forms.exports import export
from forms.realtime import apply_call, bridge


def tool_call(call_id, name, args):
    return dict(type="function_call", name=name, call_id=call_id, arguments=json.dumps(args))


def updates(call_id, **fields):
    return tool_call(call_id, "update_form_fields", {"templateId": "travel_request", "changes":
                     [{"field": k, "value": v} for k, v in fields.items()]})


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.env = patch.dict(os.environ, FORM_DATABASE=str(Path(self.directory.name) / "drafts.db"))
        self.env.start()
        self.addCleanup(self.env.stop)
        store.initialize()
        self.draft_id = store.create()["draftId"]

    def test_correct_undo_and_export_an_immutable_revision(self):
        d = apply_call(self.draft_id, 0, updates("a", applicant="张三", origin="上海"))
        self.assertEqual(d["templateId"], "travel_request")
        event = updates("b", applicant="王五", lodging_budget="0")
        d = apply_call(self.draft_id, 1, event)
        self.assertEqual(d["values"]["origin"], "上海")
        self.assertEqual(apply_call(self.draft_id, 1, event)["revision"], 2)
        store.mutate(self.draft_id, 2, lambda d: store.undo(d, None))
        self.assertEqual(store.get(self.draft_id)["values"]["applicant"], "张三")
        snap = store.get_snapshot(self.draft_id, 2)
        for kind in ("html", "pdf", "json"):
            self.assertTrue(unquote(export(snap, kind)[2]).endswith("''差旅申请表." + kind))
        document = json.loads(export(snap, "json")[0])
        self.assertNotIn("revision", document)
        self.assertNotIn("schemaVersion", document)
        self.assertEqual(document["values"]["lodging_budget"], 0)
        html = export(snap, "html")[0].decode()
        self.assertIn("王五", html)
        self.assertNotIn("版本", html)
        self.assertTrue(export(snap, "pdf")[0].startswith(b"%PDF"))

    def test_ambiguous_followup_and_stale_response(self):
        apply_call(self.draft_id, 0, updates("a", transport_budget="600", lodging_budget="800"))
        ask = tool_call("b", "ask_clarification", {"question": "要改哪项预算？", "context": "改成一千"})
        d = apply_call(self.draft_id, 1, ask)
        self.assertEqual(d["pending"]["context"], "改成一千")
        d = apply_call(self.draft_id, 2, updates("c", lodging_budget="1000"))
        self.assertIsNone(d["pending"])
        self.assertEqual(d["values"]["transport_budget"], 600)
        with self.assertRaises(store.DraftError):
            apply_call(self.draft_id, 2, updates("late", lodging_budget="800"))
        self.assertEqual(store.get(self.draft_id)["values"]["lodging_budget"], 1000)

    def test_invalid_batch_rolls_back_and_course_template_is_separate(self):
        with self.assertRaises(store.DraftError):
            apply_call(self.draft_id, 0, updates("bad", applicant="王五", nights="2.5"))
        self.assertIsNone(store.get(self.draft_id)["templateId"])
        d = store.mutate(self.draft_id, 0, lambda d: store.change(d, "course_progress",
                         {"progress":"完成转写","next_steps":"接入纠错"}, "manual"))
        self.assertEqual(len(d["values"]), 10)
        with self.assertRaises(store.DraftError):
            apply_call(self.draft_id, 1, updates("wrong", applicant="张三"))
        with self.assertRaises(store.DraftError):
            store.mutate(self.draft_id, 1, store.submit)

    def test_named_save_search_and_snapshot(self):
        apply_call(self.draft_id, 0, updates("fill", applicant="张三"))
        self.assertEqual(store.list_saved(), [])
        save = lambda d: store.save_named(d, "  杭州 NLP_100%  ", {"applicant": "王五"})
        named = store.mutate(self.draft_id, 1, save)
        self.assertEqual(named["revision"], named["savedRevision"])
        self.assertEqual(store.mutate(self.draft_id, 2, save)["revision"], 2)
        row, = store.list_saved("nlp_100%")
        self.assertEqual(row["name"], "杭州 NLP_100%")
        apply_call(self.draft_id, 2, updates("correction", applicant="李四"))
        self.assertEqual(store.get_snapshot(row["draftId"], row["savedRevision"])["values"]["applicant"], "王五")
        self.assertEqual(store.get(self.draft_id)["values"]["applicant"], "李四")
        store.mutate(self.draft_id, 3, lambda d: store.save_named(d, "杭州培训", {}))
        self.assertEqual(store.list_saved("_"), [])
        self.assertEqual(store.list_saved("%"), [])
        self.assertEqual(len(store.list_saved()), 1)
        other = store.create("course_progress")
        store.mutate(other["draftId"], 0, lambda d: store.save_named(d, "杭州培训", {}))
        self.assertEqual({r["draftId"] for r in store.list_saved("杭州")}, {other["draftId"], self.draft_id})

    def test_delete_draft_preserves_only_the_named_snapshot_and_other_drafts(self):
        other = store.create("travel_request")
        save = lambda d: store.save_named(d, "杭州", {"applicant": "张三"})
        apply_call(self.draft_id, 0, updates("fill", applicant="李四"))
        named = store.mutate(self.draft_id, 1, save)
        store.mutate(other["draftId"], 0, save)
        apply_call(self.draft_id, 2, updates("edit", applicant="王五"))
        store.delete_draft(self.draft_id)
        store.delete_draft(self.draft_id)
        with self.assertRaises(store.DraftError):
            store.get(self.draft_id)
        with self.assertRaises(store.DraftError):
            store.get_snapshot(self.draft_id, 3)
        self.assertEqual(store.get_snapshot(self.draft_id, 2)["values"]["applicant"], "张三")
        self.assertEqual({r["draftId"]: bool(r["hasDraft"]) for r in store.list_saved("杭")},
                         {self.draft_id: False, other["draftId"]: True})
        store.delete_saved(self.draft_id, named["savedRevision"])
        store.delete_saved(self.draft_id, named["savedRevision"])
        with self.assertRaises(store.DraftError):
            store.get_snapshot(self.draft_id, 2)
        self.assertEqual([r["draftId"] for r in store.list_saved()], [other["draftId"]])

    def test_delete_legacy_history_preserves_draft_and_allows_resaving(self):
        draft_id = self.draft_id
        apply_call(draft_id, 0, updates("fill", applicant="王五"))
        save = lambda d: store.save_named(d, "差旅", {})
        store.mutate(draft_id, 1, save)
        with store.connection(True) as db:
            db.execute("DROP TABLE saved_forms")
        store.initialize()
        self.assertEqual(store.list_saved()[0]["name"], "差旅")
        working = store.delete_saved(draft_id, 2)
        self.assertEqual(working["values"]["applicant"], "王五")
        store.initialize()
        self.assertEqual(store.list_saved(), [])
        store.mutate(draft_id, working["revision"], save)
        with self.assertRaises(store.DraftError):
            store.delete_saved(draft_id, 2)
        self.assertEqual(len(store.list_saved()), 1)

    def test_failed_save_keeps_name_and_fields_together(self):
        apply_call(self.draft_id, 0, updates("fill", applicant="张三"))
        for name, fields in [("   ", {"applicant":"李四"}), ("十一月", {"applicant":"李四", "nights":"-1"})]:
            with self.assertRaises(store.DraftError):
                store.mutate(self.draft_id, 1, lambda d: store.save_named(d, name, fields))
        with self.assertRaises(store.DraftError):
            store.mutate(self.draft_id, 0, lambda d: store.save_named(d, "旧版本", {}))
        self.assertEqual(store.list_saved(), [])
        d = store.get(self.draft_id)
        self.assertEqual((d["revision"], d["values"]["applicant"]), (1, "张三"))

    def test_new_templates_correct_submit_save_and_export(self):
        cases = [
            ("equipment_repair", dict(reporter="王五", equipment="投影仪", location="三楼302", fault="黑屏",
                                      asset_number="0012"), "location", "三楼305", "三楼305"),
            ("leave_request", dict(applicant="王五", leave_type="事假", start_date="2026-12-09",
                                  end_date="2026-12-09", start_time="下午", end_time="下午", reason="办理证件"),
             "end_time", "16：30", "16:30"),
            ("experiment_record", dict(experimenter="王五", experiment="语音识别", experiment_date="2026-12-03",
                                       observations="识别率85%"), "observations", "识别率88%", "识别率88%"),
            ("expense_claim", dict(claimant="王五", expense_type="交通费", expense_date="2026-12-02",
                                   amount="218", purpose="参会", receipt_count="1"), "amount", "218.50", 218.5)
        ]
        for template, values, field, new, expected in cases:
            with self.subTest(template=template):
                draft_id = store.create()["draftId"]
                def update(call, revision, updates):
                    return apply_call(draft_id, revision, tool_call(call, "update_form_fields", {
                        "templateId": template, "changes": [{"field": k, "value": v} for k, v in updates.items()]}))
                initial = update("first", 0, values)
                d = update("correct", 1, {field: new})
                self.assertEqual(d["values"], {**initial["values"], field: expected})
                store.mutate(draft_id, 2, store.submit)
                title = store.TEMPLATES[template]["title"]
                d = store.mutate(draft_id, 3, lambda d: store.save_named(d, title, {}))
                row, = store.list_saved(title)
                snap = store.get_snapshot(row["draftId"], row["savedRevision"])
                self.assertEqual(snap["status"], "submitted")
                self.assertEqual(json.loads(export(snap, "json")[0])["values"][field], expected)
                self.assertIn(title, export(snap, "html")[0].decode())
                self.assertTrue(export(snap, "pdf")[0].startswith(b"%PDF"))

    def test_leave_dates_and_times_validate_together(self):
        d = store.create("leave_request")
        def edit(values):
            return store.mutate(d["draftId"], d["revision"], lambda draft: store.change(draft, "leave_request", values, "manual"))
        for values in [
            {"start_date": "2026-12-09", "end_date": "2026-12-08"},
            {"start_date": "2026-12-09", "end_date": "2026-12-09", "start_time": "下午", "end_time": "上午"},
            {"start_date": "2026-12-09", "end_date": "2026-12-09", "start_time": "14:30", "end_time": "09:00"},
            {"start_time": "25:00"}
        ]:
            with self.assertRaises(store.DraftError):
                edit(values)
        self.assertEqual(edit({"start_time": "9:05"})["values"]["start_time"], "09:05")

    def test_websocket_bridge_audio_and_cancelled_work(self):
        async def scenario():
            class Provider:
                def __init__(self):
                    self.events, self.sent = asyncio.Queue(), asyncio.Queue()

                async def send(self, raw):
                    await self.sent.put(json.loads(raw))

                async def __aiter__(self):
                    while True:
                        yield json.dumps(await self.events.get())

            class Browser:
                def __init__(self):
                    self.out, self.input = asyncio.Queue(), asyncio.Queue()

                async def receive(self):
                    return await self.input.get()

                async def send_json(self, obj):
                    await self.out.put(obj)

            browser, provider = Browser(), Provider()
            task = asyncio.create_task(bridge(browser, self.draft_id, provider))
            setup = await provider.sent.get()
            self.assertEqual(setup["session"]["turn_detection"]["type"], "smart_turn_v2")
            await provider.events.put({"type":"session.updated"})
            self.assertEqual((await browser.out.get())["type"], "ready")
            await provider.events.put({"type":"error", "error":{"message":"service vendor / private model ID"}})
            error = await browser.out.get()
            self.assertEqual(error["type"], "error")
            self.assertIn("重试", error["text"])
            self.assertNotIn("private model ID", error["text"])
            await browser.input.put({"type":"websocket.receive","bytes":bytes(3200)})
            self.assertEqual((await provider.sent.get())["type"], "input_audio_buffer.append")
            for n, status in enumerate(["cancelled","completed"]):
                rid = str(n)
                await provider.events.put({"type":"input_audio_buffer.speech_started"})
                await provider.events.put({"type":"response.created","response":{"id":rid}})
                call = updates("call-"+rid, applicant="张三" if n == 0 else "王五")
                await provider.events.put({**call,"type":"response.function_call_arguments.done", "response_id":rid})
                await provider.events.put({"type":"response.done","response":{"id":rid,"status":status,"output":[call]}})
                while (await browser.out.get())["type"] != "turn_end":
                    pass
                self.assertEqual(store.get(self.draft_id)["revision"], n)
            self.assertEqual(store.get(self.draft_id)["values"]["applicant"], "王五")
            self.assertEqual((await provider.sent.get())["item"]["type"], "function_call_output")
            await browser.input.put({"type":"websocket.disconnect"})
            await task
        asyncio.run(asyncio.wait_for(scenario(), 5))
