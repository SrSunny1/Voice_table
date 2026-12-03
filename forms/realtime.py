import asyncio
import base64
import json
import os
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlencode, urlsplit, urlunsplit, parse_qsl
from zoneinfo import ZoneInfo

import websockets
from dotenv import dotenv_values
from fastapi import WebSocketDisconnect

from . import store
from .dictation import labeled_values, voice_values


@dataclass
class Turn:
    sequence: int
    base: int
    final: bool = False
    ended: bool = False
    explicit: bool = False
    skipped: bool = False


def settings():
    cfg = {**dotenv_values(store.ROOT / ".env"), **os.environ}
    model = cfg.get("QWEN_MODEL") or "qwen-audio-3.1-realtime-plus"
    region = cfg.get("QWEN_REGION") or "cn-beijing"
    workspace = cfg.get("DASHSCOPE_WORKSPACE_ID")
    url = cfg.get("QWEN_REALTIME_URL")
    if not url and workspace:
        url = f"wss://{workspace}.{region}.maas.aliyuncs.com/api-ws/v1/realtime"
    if url:
        parts = urlsplit(url)
        query = dict(parse_qsl(parts.query))
        query.setdefault("model", model)
        url = urlunsplit((*parts[:3], urlencode(query), ""))
    return cfg.get("DASHSCOPE_API_KEY"), url, model


def tool(name, description, properties, required):
    return {"type": "function", "function": {"name": name, "description": description,
            "parameters": {"type": "object", "properties": properties, "required": required}}}


TEXT = {"type": "string"}


def session_tools(templates):
    return [
        tool("update_form_fields", "边听边填草稿。意图指向一个模板时立即选定并写入已经听清的字段。其余字段留待后续填写。用户只选模板时可传空列表。",
             {"templateId": {"type": "string", "enum": [t["id"] for t in templates]},
              "changes": {"type": "array", "items": {"type": "object", "properties":
                          {"field": TEXT, "value": {"type": "string", "description": "最终值；明确清空时传空字符串"}},
                          "required": ["field", "value"]}}}, ["templateId", "changes"]),
        tool("ask_clarification", "仅在当前口述存在两种合理解释且必须消歧时追问。草稿允许缺少姓名和其他必填项，缺项本身无需追问。",
             {"question": TEXT, "context": {"type": "string", "description": "保留用户已经说出的内容，包括待填写的新值"}},
             ["question", "context"]),
        tool("undo_last_change", "用户明确要求撤销上一轮修改时执行。", {}, [])
    ]


def instructions(draft, templates):
    now = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    catalog = {t["id"]: {"名称": t["title"], "字段": {f["id"]: f["label"] + "/" + f["type"] for f in t["fields"]}}
               for t in templates}
    state = dict(templateId=draft["templateId"], values=draft["values"], pending=draft["pending"],
                 lastChange=draft["history"][-1:] or [])
    return f"""你是中文实时语音填表助手。当前上海日期 {now}。模板定义 {json.dumps(catalog, ensure_ascii=False)}。
当前草稿 {json.dumps(state, ensure_ascii=False)}。草稿和后续工具执行结果为准。每次用户输入最多调用一个工具。
对外自称“语音填报助手”。界面回复和追问只谈填表，省略后台服务商、模型名称和接入细节。填写字段时保留用户口述的专有名词。
你在做即时草稿录入。只要能确定模板和任一字段，本轮直接调用 update_form_fields 并结束。必填检查发生在用户点击提交时；
不要为了缺少姓名、日期或其他字段发起追问，也无需让用户确认已明确的模板。比如“明天下午请半天事假”立即写入 leave_request 的假别、日期和时段，姓名暂空。
自定义模板与内置模板均可选择。按模板名称和字段含义识别意图，字段键严格使用所列 ID。模板已定则只填该模板。未选模板时优先遵从用户点名，其次判断意图：设备故障、请求维修用设备报修单；缺勤、病假、事假用请假申请单；
汇报项目阶段进展用课程阶段进展表；记录具体实验的条件、测量值或观察用实验记录表。出行前申请行程和预算用差旅申请表，
已经发生的开支、发票和报销用费用报销单。只有姓名、日期、城市或金额等共有信息时，询问最相关的候选模板并保留原话。
澄清时在 context 中保留用户已说的所有有用信息和待确认的值，下轮结合回答一次写入。
用户明确给出的事实才可填写。没有提及的字段省略。用户提到多个字段时合并。更正覆盖该字段，补充则合并原文。
“错了，申请人是王五”应把 applicant 改为王五。同一句改口以最后明确值为准。
“改成一千”若刚改了两项预算，询问交通预算还是住宿预算；仅有唯一合理字段时可以沿用。
课程表里区分当前进展和下一步计划。实验表把实验名称、实验条件、观察结果分别填写。例如“在教室噪声条件下做语音识别实验”对应 experiment 为“语音识别实验”、conditions 为“教室噪声”。observations 保留指标名称、数字、单位和定性结果；更正某一指标时保留其他观察。
房间号写入报修地点，如“三楼302，改成305”保留楼层；设备编号保留前导零。期望修复时间可保留“下午上课前”等原话。
请假日期转 YYYY-MM-DD。时段用上午、下午、晚上等原话，明确钟点用 HH:mm。“周三下午请半天”起止均为该日下午，改到周四则同时更新两个日期。
只给日期时可留空时段。各模板日期都用 YYYY-MM-DD，金额用人民币元，计数用整数。“二百一十八块五”写 218.50；票据张数与金额分别填写。
日期、姓名用字或指代有冲突就追问。用户想撤销时调用 undo_last_change。无填表意图时简短回复。
成功写入由界面反馈。只使用上述工具，不虚构字段、数据或执行结果。"""


def apply_call(draft_id, base, item):
    args = json.loads(item.get("arguments", "{}"))
    if not isinstance(args, dict):
        raise store.DraftError("未能理解这次修改，请再说一次。")
    name = item.get("name")

    def operation(draft):
        if name == "update_form_fields":
            changes = args.get("changes")
            if not isinstance(changes, list) or any(not isinstance(x, dict) or not isinstance(x.get("field"), str)
                                                   or "value" not in x for x in changes):
                raise store.DraftError("未能确定要修改的内容，请说明字段和新值。")
            updates = {c["field"]: c["value"] for c in changes}
            template = args.get("templateId")
            store.change(draft, template, voice_values(template, updates, draft["values"]), "voice")
        elif name == "ask_clarification":
            question, context = args.get("question"), args.get("context")
            if not isinstance(question, str) or not question.strip() or not isinstance(context, str):
                raise store.DraftError("请再说一次需要填写的内容。")
            draft["pending"] = {"question": question[:500], "context": context[:10000]}
        elif name == "undo_last_change":
            store.undo(draft, None)
        else:
            raise store.DraftError("无法识别此工具。")

    return store.mutate(draft_id, base, operation, item["call_id"])


async def bridge(browser, draft_id, upstream):
    draft = store.get(draft_id)
    responses, calls, speech_items, writers = {}, {}, {}, {}
    queued = deque()
    latest = Turn(0, draft["revision"], final=True, ended=True)
    active_response = None
    invalidated = set()
    ready = asyncio.Event()

    def new_turn():
        nonlocal latest
        latest = Turn(latest.sequence + 1, store.get(draft_id)["revision"])
        return latest

    def pending_audio():
        return any(not (t.skipped or t.explicit or (t.final and t.ended)) for t in speech_items.values())

    def eligible_base(turn, current):
        # Results from earlier turns on this socket may arrive while the user speaks.
        # Manual edits and newer turns retain their optimistic concurrency protection.
        if all(writers.get(r, float("inf")) <= turn.sequence for r in range(turn.base + 1, current + 1)):
            return current
        return turn.base

    def remember_write(turn, before, updated):
        if updated["revision"] > before:
            writers[updated["revision"]] = turn.sequence

    async def write_labels(turn, text, item_id):
        current = store.get(draft_id)
        if current["pending"] and writers.get(current["revision"]) != turn.sequence:
            return
        template = current["templateId"]
        updates = labeled_values(template, text)
        if not updates:
            return
        # A late transcript may fill unrelated fields without undoing a later correction.
        before = current["revision"]
        base = eligible_base(turn, before)
        if base != before and all(r in writers for r in range(turn.base + 1, before + 1)):
            protected = {c["field"] for h in current["history"] if h["revision"] > turn.base
                         and writers.get(h["revision"], 0) > turn.sequence for c in h["changes"]}
            updates = {k: v for k, v in updates.items() if k not in protected}
            base = before
        try:
            values = voice_values(template, updates, current["values"])
            # If a value needs semantic interpretation, let the ordinary tool path handle it.
            for field in store.fields(template):
                if field["id"] in values:
                    store.normalize(field, values[field["id"]])
        except store.DraftError:
            return
        try:
            updated = store.mutate(draft_id, base, lambda d: store.change(d, template, values, "voice"),
                                   "transcript:" + item_id if item_id else None)
        except store.DraftError as exc:
            await browser.send_json({"type": "error", "text": str(exc)})
            return
        remember_write(turn, before, updated)
        turn.explicit = True
        await browser.send_json({"type": "draft", "draft": updated})
        if updated["revision"] != before:
            await sync()

    async def send(obj):
        await upstream.send(json.dumps(obj, ensure_ascii=False))

    def session_schema(current):
        template = current["templateId"]
        templates = [store.template_definition(template)] if template else store.available_templates()
        return {"tools": session_tools(templates), "instructions": instructions(current, templates)}

    async def sync():
        await send({"type": "session.update", "session": session_schema(store.get(draft_id))})

    await send({"type": "session.update", "session": {
        "modalities": ["text"], "input_audio_format": "pcm", "turn_detection": {"type": "smart_turn_v2"},
        "input_audio_transcription": {"language": "zh"}, **session_schema(draft)
    }})

    async def client():
        await asyncio.wait_for(ready.wait(), 15)
        while True:
            incoming = await browser.receive()
            if incoming["type"] == "websocket.disconnect":
                return
            data = incoming.get("bytes")
            if data is not None:
                if 0 < len(data) <= 65536:
                    await send({"type": "input_audio_buffer.append", "audio": base64.b64encode(data).decode()})
                continue
            event = json.loads(incoming["text"])
            if event.get("type") == "sync":
                await sync()
            elif event.get("type") == "text" and str(event.get("text", "")).strip():
                turn = new_turn()
                turn.final = True
                queued.append(turn)
                await sync()
                await send({"type": "conversation.item.create", "item": {"type": "message", "role": "user",
                            "content": [{"type": "input_text", "text": event["text"][:20000]}]}})
                await send({"type": "response.create", "response": {"modalities": ["text"]}})
            elif event.get("type") == "close":
                return

    async def server():
        nonlocal active_response
        async for raw in upstream:
            e = json.loads(raw)
            kind = e.get("type", "")
            if kind == "session.updated":
                if not ready.is_set():
                    ready.set()
                    await browser.send_json({"type": "ready"})
            elif kind == "error":
                await browser.send_json({"type": "error", "text": "语音服务暂时无法处理这次请求，请稍后重试。"})
                if not ready.is_set():
                    return
            elif kind == "input_audio_buffer.speech_started":
                turn = new_turn()
                speech_items[e.get("item_id", "")] = turn
                if active_response:
                    invalidated.add(active_response)
                await browser.send_json({"type": "hearing"})
            elif kind == "input_audio_buffer.speech_stopped" and e.get("reason") == "turn_invalid":
                turn = speech_items.get(e.get("item_id", ""), latest)
                turn.skipped = turn.ended = True
                await browser.send_json({"type": "turn_end", "status": "skipped", "pending": pending_audio()})
            elif kind == "input_audio_buffer.committed":
                queued.append(speech_items.get(e.get("item_id", ""), latest))
            elif kind == "conversation.item.input_audio_transcription.failed":
                turn = speech_items.get(e.get("item_id", ""), latest)
                turn.final = True
                await browser.send_json({"type": "speech_progress", "pending": pending_audio()})
            elif kind.startswith("conversation.item.input_audio_transcription."):
                done = kind.endswith(".completed")
                if done or kind.endswith(".delta") or kind.endswith(".text"):
                    text = e.get("transcript") if done else (e.get("text") or e.get("delta") or "") + (e.get("stash") or "")
                    if text:
                        item_id = e.get("item_id", "")
                        await browser.send_json(dict(type="transcript", text=text, final=done, item=item_id))
                    if done:
                        item_id = e.get("item_id", "")
                        turn = speech_items.get(item_id)
                        if turn is None:
                            turn = speech_items[item_id] = new_turn()
                        if not turn.final:
                            turn.final = True
                            if text:
                                await write_labels(turn, text, item_id)
                        await browser.send_json({"type": "speech_progress", "pending": pending_audio()})
            elif kind == "response.created":
                active_response = e["response"]["id"]
                responses[active_response] = queued.popleft() if queued else latest
            elif kind == "response.output_item.added" and e.get("item", {}).get("type") == "function_call":
                item = e["item"]
                calls[item["call_id"]] = {**item, "response_id": e.get("response_id", active_response)}
            elif kind == "response.function_call_arguments.done":
                calls.setdefault(e["call_id"], {}).update({**e, "type": "function_call"})
            elif kind == "response.text.done" and e.get("text"):
                await browser.send_json({"type": "message", "text": e["text"]})
            elif kind == "response.done":
                response = e["response"]
                rid = response["id"]
                turn = responses.pop(rid, None)
                completed = response.get("status") == "completed" and rid not in invalidated
                invalidated.discard(rid)
                if active_response == rid:
                    active_response = None
                if turn:
                    turn.ended = True
                if response.get("status") == "failed" and not (turn and turn.explicit):
                    await browser.send_json({"type": "error", "text": "本轮语音处理失败，请重说最后一句。"})
                outputs = {k: v for k, v in calls.items() if v.get("response_id") == rid}
                for item in response.get("output", []):
                    if item.get("type") == "function_call" and item.get("call_id"):
                        cid = item["call_id"]
                        outputs[cid] = {**outputs.get(cid, {}), **item}
                for item in outputs.values():
                    if item.get("type") != "function_call" or not item.get("call_id"):
                        continue
                    args = {**calls.pop(item["call_id"], {}), **item}
                    if not completed or turn is None:
                        continue
                    try:
                        updated = store.get(draft_id)
                        before = updated["revision"]
                        if not turn.explicit:
                            updated = apply_call(draft_id, eligible_base(turn, before), args)
                            remember_write(turn, before, updated)
                        outcome = {"ok": True, "revision": updated["revision"], "templateId": updated["templateId"],
                                   "values": updated["values"], "pending": updated["pending"]}
                        await browser.send_json({"type": "draft", "draft": updated})
                    except (ValueError, KeyError, TypeError) as exc:
                        message = str(exc) if isinstance(exc, store.DraftError) else "未能读取这次修改，请再说一次。"
                        outcome = {"ok": False, "message": message}
                        await browser.send_json({"type": "error", "text": message})
                    await send({"type": "conversation.item.create", "item": {"type": "function_call_output",
                                "call_id": item["call_id"], "output": json.dumps(outcome, ensure_ascii=False)}})
                await browser.send_json({"type": "turn_end", "status": response.get("status"), "pending": pending_audio()})

    tasks = [asyncio.create_task(client()), asyncio.create_task(server())]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def realtime(browser, draft_id):
    await browser.accept()
    try:
        store.get(draft_id)
        key, url, _ = settings()
        if not key or not url:
            raise store.DraftError("语音和文字补充暂不可用。你可以手动编辑表单并导出。")
        async with websockets.connect(url, additional_headers={"Authorization": "Bearer " + key},
                                      open_timeout=12, max_size=8*1024*1024) as upstream:
            await bridge(browser, draft_id, upstream)
    except WebSocketDisconnect:
        pass
    except Exception as exc:
        message = str(exc) if isinstance(exc, store.DraftError) else "语音连接已中断，请检查网络后重试。"
        try:
            await browser.send_json({"type": "error", "text": message})
        except (RuntimeError, WebSocketDisconnect):
            pass
    finally:
        try:
            await browser.close()
        except (RuntimeError, WebSocketDisconnect):
            pass
