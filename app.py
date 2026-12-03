import os
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

from fastapi import FastAPI, Body, Request, WebSocket
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

from forms import store
from forms.exports import export
from forms.realtime import realtime, settings


@asynccontextmanager
async def lifespan(app):
    store.initialize()
    yield


app = FastAPI(title="智能语音表单", lifespan=lifespan)
extra_hosts = [h.strip() for h in os.environ.get("ALLOWED_HOSTS", "").split(",") if h.strip()]
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "[::1]", "testserver", *extra_hosts])


@app.exception_handler(store.DraftError)
async def invalid(request, exc):
    return JSONResponse({"detail": str(exc)}, status_code=exc.status)


def same_origin(headers):
    origin = headers.get("origin")
    return not origin or urlsplit(origin).netloc == headers.get("host")


@app.middleware("http")
async def local_requests(request: Request, call_next):
    if request.method == "POST" and not same_origin(request.headers):
        return JSONResponse({"detail": "请从本机应用页面操作。"}, status_code=403)
    return await call_next(request)


@app.get("/api/config")
def config():
    key, url, _ = settings()
    return {"schemaVersion": store.CATALOG["schemaVersion"], "templates": store.available_templates(),
            "fieldTypes": store.FIELD_TYPES, "voiceConfigured": bool(key and url)}


@app.post("/api/templates", status_code=201)
def create_template(body: dict = Body(...)):
    return store.save_template(body)


@app.post("/api/templates/{template_id}/revise")
def revise_template(template_id: str, body: dict = Body(...)):
    return store.save_template(body, template_id)


@app.post("/api/templates/{template_id}/delete")
def delete_template(template_id: str):
    store.delete_template(template_id)
    return {"deleted": True}


@app.post("/api/drafts")
def new(body: dict = Body(...)):
    return store.create(body.get("templateId"))


@app.get("/api/drafts/{draft_id}")
def draft(draft_id: str):
    return store.get(draft_id)


@app.get("/api/saved-forms")
def saved_forms(q: str = ""):
    return store.list_saved(q)


@app.get("/api/drafts/{draft_id}/revisions/{revision}")
def draft_revision(draft_id: str, revision: int):
    return store.get_snapshot(draft_id, revision)


@app.post("/api/drafts/{draft_id}/delete")
def delete_draft(draft_id: str):
    store.delete_draft(draft_id)
    return {"deleted": True}


@app.post("/api/saved-forms/{draft_id}/{revision}/delete")
def delete_saved(draft_id: str, revision: int):
    return {"draft": store.delete_saved(draft_id, revision)}


@app.post("/api/drafts/{draft_id}/{action}")
def modify(draft_id: str, action: str, body: dict = Body(...)):
    def apply(d):
        if action == "edit":
            store.change(d, d["templateId"], body.get("values"), "manual", clear_pending=False)
        elif action == "save":
            store.save_named(d, body.get("name"), body.get("values", {}))
        elif action == "select":
            store.bind(d, body.get("templateId"))
        elif action == "undo":
            store.undo(d, body.get("target"))
        elif action == "submit":
            store.submit(d)
        elif action == "dismiss":
            d["pending"] = None
        else:
            raise store.DraftError("操作不存在。", 404)
    return store.mutate(draft_id, body.get("revision"), apply)


@app.get("/api/drafts/{draft_id}/export/{kind}")
def download(draft_id: str, kind: str, revision: int):
    data, mime, name = export(store.get_snapshot(draft_id, revision), kind)
    return Response(data, media_type=mime, headers={"Content-Disposition": name, "Cache-Control": "no-store"})


@app.websocket("/api/voice/{draft_id}")
async def voice(socket: WebSocket, draft_id: str):
    if not same_origin(socket.headers):
        await socket.close(code=1008)
        return
    await realtime(socket, draft_id)


app.mount("/", StaticFiles(directory=store.ROOT / "web", html=True), name="web")
