import asyncio
import json
import os
from datetime import date
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from forms import store
from forms.dictation import labeled_values, voice_values
from forms.realtime import bridge


TEMPLATE = "leave_request"
FIRST = ("申请人张三请假类型事假，开始日期12月1日，开始时段12月1日7点，"
         "结束日期12月8日，结束时段12月8日10点，请假事由。")
TRANSCRIPT = "conversation.item.input_audio_transcription."


class DictationTests(unittest.TestCase):
    def test_labels_and_spoken_clock(self):
        fields = labeled_values(TEMPLATE, FIRST)
        expected = dict(applicant="张三", leave_type="事假", start_date="2026-12-01", start_time="07:00",
                        end_date="2026-12-08", end_time="10:00")
        self.assertEqual(voice_values(TEMPLATE, fields, {}, date(2026, 1, 1)), expected)
        for text in ["申请人是不是张三？", "请假事由怎么填", "申请人张三，我还想撤销上一项"]:
            self.assertFalse(labeled_values(TEMPLATE, text))
        self.assertEqual(labeled_values(TEMPLATE, "错了，申请人是王五。"), {"applicant": "王五"})
        self.assertEqual(voice_values(TEMPLATE, {"start_time": "十二月八日下午三点半"}, {}, date(2026, 1, 1)),
                         {"start_time": "15:30", "start_date": "2026-12-08"})
        with self.assertRaises(store.DraftError):
            voice_values(TEMPLATE, dict(start_date="2026-12-01", start_time="12月8日7点"), {})


class BridgeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, FORM_DATABASE=str(Path(tmp.name) / "draft.db"))
        env.start()
        self.addCleanup(env.stop)
        store.initialize()
        self.id = store.create(TEMPLATE)["draftId"]
        self.events, self.out, self.input = asyncio.Queue(), asyncio.Queue(), asyncio.Queue()
        self.task = asyncio.create_task(bridge(self, self.id, self))
        await self.event("session.updated")
        await self.until("ready")

    async def asyncTearDown(self):
        await self.input.put({"type": "websocket.disconnect"})
        await asyncio.wait_for(self.task, 2)

    async def __aiter__(self):
        while True:
            yield json.dumps(await self.events.get())

    async def send(self, raw):
        pass

    async def receive(self):
        return await self.input.get()

    async def send_json(self, event):
        await self.out.put(event)

    async def event(self, kind, **kwargs):
        await self.events.put(dict(type=kind, **kwargs))

    async def until(self, kind):
        async with asyncio.timeout(2):
            while True:
                event = await self.out.get()
                if event["type"] == kind:
                    return event

    async def start(self, item):
        await self.event("input_audio_buffer.speech_started", item_id=item)
        await self.until("hearing")
        await self.event("input_audio_buffer.committed", item_id=item)
        await self.event("response.created", response={"id": "response-" + item})

    async def done(self, item, status="completed", output=None):
        await self.event("response.done", response={"id": "response-" + item, "status": status,
                                                   "output": output or []})
        return await self.until("turn_end")

    async def final(self, item, text):
        await self.event(TRANSCRIPT + "completed", item_id=item, transcript=text)
        return await self.until("speech_progress")

    async def test_transcripts_alone_fill_two_turns_and_correction_is_undoable(self):
        await self.start("a")
        await self.event(TRANSCRIPT + "delta", item_id="a", delta="申请人李四")
        self.assertFalse((await self.until("transcript"))["final"])
        self.assertEqual(store.get(self.id)["revision"], 0)
        self.assertTrue((await self.done("a"))["pending"])
        self.assertFalse((await self.final("a", FIRST))["pending"])
        self.assertEqual(store.get(self.id)["revision"], 1)
        await self.start("b")
        await self.final("b", "请假事由：看病。")
        await self.final("b", "请假事由：看病。")
        await self.done("b")
        draft = store.get(self.id)
        self.assertEqual(draft["revision"], 2)
        self.assertEqual(draft["values"]["reason"], "看病")
        self.assertTrue(all(draft["values"][f["id"]] for f in store.fields(TEMPLATE) if f["required"]))
        await self.start("c")
        await self.final("c", "错了，申请人是王五")
        await self.done("c", output=[dict(type="function_call", name="update_form_fields", call_id="redundant",
                             arguments=json.dumps({"templateId": TEMPLATE, "changes": [{"field":"applicant", "value":"李四"}]}))])
        self.assertEqual(store.get(self.id)["values"]["applicant"], "王五")
        undone = store.mutate(self.id, 3, lambda d: store.undo(d, None))
        self.assertEqual(undone["values"]["applicant"], "张三")

    async def test_out_of_order_finals_keep_newer_correction(self):
        await self.start("a")
        await self.start("b")
        self.assertTrue((await self.done("a", "cancelled"))["pending"])
        await self.final("b", "错了，申请人是王五")
        await self.done("b")
        self.assertFalse((await self.final("a", "申请人张三，请假类型事假"))["pending"])
        d = store.get(self.id)
        self.assertEqual((d["values"]["applicant"], d["values"]["leave_type"]), ("王五", "事假"))

    async def test_late_transcript_respects_manual_edit(self):
        await self.start("a")
        store.mutate(self.id, 0, lambda d: store.change(d, TEMPLATE, {"applicant": "王五"}, "manual"))
        await self.final("a", "申请人张三。")
        self.assertEqual(store.get(self.id)["values"]["applicant"], "王五")
        await self.done("a")
