"""Conversation thread CRUD, feedback, workspace attachments & message history routes."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import asdict

from fastapi import APIRouter, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import Response
from fastapi.routing import APIRoute

from agent_runtime.api.deps import caller_scope_async, capacity_response, require_access_async, visible_files
from agent_runtime.api.schemas import CreateThreadRequest, MessageFeedbackRequest
from agent_runtime.framework.core.config import log_event, call_sync_or_async, uid
from agent_runtime.framework.core.security.models import workspace_resource
from agent_runtime.framework.core.runs import RunNotFoundError
from agent_runtime.framework.tools.builtins import normalize_logical_path
from agent_runtime.infra.documents import (
    MAX_ATTACHMENT_BYTES,
    MAX_FILES_PER_THREAD,
    DocumentValidationError,
    build_content_disposition,
    parse_uploaded_document,
    safe_download_content_type,
)

router = APIRouter(tags=["Conversation & Runs"])


@router.get("/threads", summary="列出当前用户的非空历史会话")
async def list_threads(req: Request):
    scope = await caller_scope_async(req)
    threads = await asyncio.to_thread(req.app.state.runtime.store.list_threads, scope)
    return {"threads": threads}


@router.post("/threads", summary="显式创建会话记录")
async def create_thread(req: Request, body: CreateThreadRequest):
    scope = await caller_scope_async(req)
    tid = body.thread_id or uid("th")
    try:
        row = await asyncio.to_thread(
            req.app.state.runtime.store.create_thread, scope, tid, str(body.title or "新对话")[:150]
        )
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    return {k: row[k] for k in ("thread_id", "title", "created_at")}


@router.get("/threads/{thread_id}/messages", summary="获取会话完整历史消息")
async def list_messages(thread_id: str, req: Request):
    scope = await caller_scope_async(req)
    store = req.app.state.runtime.store
    try:
        await asyncio.to_thread(store.own_thread, scope, thread_id)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    msgs = await asyncio.to_thread(store.list_messages, thread_id)
    feedback_rows = await asyncio.to_thread(store.list_thread_feedback, scope, thread_id)
    rows = [asdict(m) for m in msgs]
    feedback_by_trace = {
        str(f["trace_id"]): {
            "feedback_id": f["feedback_id"],
            "rating": f["rating"],
            "reason": f["reason"],
            "updated_at": f["updated_at"],
        }
        for f in feedback_rows
    }
    for m in rows:
        m["metadata"].pop("reasoning_content", None)
        tr_id = str((m.get("metadata") or {}).get("trace_id") or "")
        if m.get("role") == "assistant" and tr_id and tr_id in feedback_by_trace:
            m["feedback"] = feedback_by_trace[tr_id]
    return {"thread_id": thread_id, "messages": rows, "feedback_by_trace": feedback_by_trace}


@router.get("/threads/{thread_id}/feedback", summary="查询当前会话的点赞/点踩反馈记录")
async def list_feedback(thread_id: str, req: Request):
    scope = await caller_scope_async(req)
    try:
        items = await asyncio.to_thread(req.app.state.runtime.store.list_thread_feedback, scope, thread_id)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    return {"thread_id": thread_id, "feedback": items}


@router.post("/threads/{thread_id}/feedback", summary="保存或更新助手回复的点赞/点踩反馈")
async def submit_feedback(thread_id: str, body: MessageFeedbackRequest, req: Request):
    scope = await caller_scope_async(req)
    runtime = req.app.state.runtime
    try:
        row = await asyncio.to_thread(
            runtime.store.save_message_feedback,
            scope,
            thread_id=thread_id,
            trace_id=body.trace_id.strip(),
            rating=body.rating,
            reason=body.reason,
            msg_id=body.msg_id,
            answer_excerpt=body.answer_excerpt,
        )
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    obs = getattr(runtime, "obs", None)
    log_event(
        obs, "message_feedback",
        row["trace_id"],
        thread_id,
        rating=row["rating"],
        reason=row["reason"],
        feedback_id=row["feedback_id"],
    )
    return {"ok": True, "feedback": row}


@router.delete("/threads/{thread_id}/feedback/{trace_id}", summary="取消对某条助手回复的点赞/点踩反馈")
async def cancel_feedback(thread_id: str, trace_id: str, req: Request):
    scope = await caller_scope_async(req)
    try:
        deleted = await asyncio.to_thread(
            req.app.state.runtime.store.delete_message_feedback,
            scope,
            thread_id=thread_id,
            trace_id=trace_id,
        )
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    return {"ok": True, "deleted": deleted, "trace_id": trace_id}


@router.delete("/threads/{thread_id}", summary="删除历史会话及其消息、轨迹与工作区记录")
async def delete_thread(thread_id: str, req: Request):
    scope = await caller_scope_async(req)
    runtime = req.app.state.runtime
    with suppress(RunNotFoundError):
        await asyncio.to_thread(runtime.run_service.request_abort, scope=scope, thread_id=thread_id)
    ok = await asyncio.to_thread(runtime.store.delete_thread, scope, thread_id)
    if not ok:
        raise HTTPException(404, "对话不存在")
    return {"ok": True, "thread_id": thread_id}


def _public_workspace_file(rec) -> dict:
    return {
        "logical_path": rec.logical_path,
        "version": rec.version,
        "sha256": rec.sha256,
        "size_bytes": rec.size_bytes,
        "content_type": rec.content_type,
        "extracted_chars": rec.extracted_chars,
        "updated_by": rec.updated_by,
    }


@router.get("/threads/{thread_id}/files", summary="列出当前会话工作区文件（含上传附件与生成报告）")
async def list_thread_files(thread_id: str, req: Request):
    scope = await caller_scope_async(req)
    await require_access_async(req, scope, "artifact:read", workspace_resource(thread_id, thread_id))
    store = req.app.state.runtime.store
    try:
        await asyncio.to_thread(store.own_thread, scope, thread_id)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    files = await asyncio.to_thread(store.list_workspace_files, thread_id)
    rows = await visible_files(req, scope, thread_id, [_public_workspace_file(f) for f in files])
    return {"thread_id": thread_id, "files": rows}


class _UploadRoute(APIRoute):
    def get_route_handler(self):
        handle = super().get_route_handler()

        async def upload(request: Request):
            # FastAPI consumes multipart data before entering the endpoint.
            with capacity_response():
                async with request.app.state.runtime.upload_capacity.slot() as hold:
                    task = asyncio.create_task(handle(request))
                    hold(task)
                    try:
                        return await asyncio.shield(task)
                    except asyncio.CancelledError:
                        # A synchronous parser or file write may still be using the upload.
                        await asyncio.gather(task, return_exceptions=True)
                        raise

        return upload


async def upload_thread_file(thread_id: str, req: Request, file: UploadFile = File(...)):
    scope = await caller_scope_async(req)
    runtime = req.app.state.runtime
    store = runtime.store
    try:
        thread = await asyncio.to_thread(store.own_thread, scope, thread_id)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    raw = await file.read(MAX_ATTACHMENT_BYTES + 1)
    if len(raw) > MAX_ATTACHMENT_BYTES:
        raise HTTPException(
            413, f"文件超过大小上限（最大支持 {MAX_ATTACHMENT_BYTES // (1024 * 1024)} MiB）"
        )
    try:
        parser = req.app.state.runtime.document_parser or parse_uploaded_document
        parsed = await call_sync_or_async(parser, file.filename or "attachment.txt", raw)
    except DocumentValidationError as exc:
        raise HTTPException(exc.status_code, exc.message) from exc

    try:
        logical_path = normalize_logical_path(f"uploads/{parsed.filename}")
        if not logical_path.startswith("uploads/"):
            raise ValueError("附件路径必须位于 uploads 目录中")
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    await require_access_async(req, scope, "artifact:write", workspace_resource(thread_id, logical_path))
    try:
        rec = await asyncio.to_thread(
            store.write_workspace_binary,
            thread_id,
            logical_path,
            raw,
            extracted_text=parsed.extracted_text,
            is_binary=parsed.is_binary,
            actor_id=scope.user_id,
            content_type=parsed.content_type,
            max_files_per_thread=MAX_FILES_PER_THREAD,
            expected_thread_created_at=thread["created_at"],
        )
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc

    obs = getattr(runtime, "obs", None)
    log_event(
        obs, "workspace_file_uploaded",
        "upload",
        thread_id,
        path=rec.logical_path,
        size_bytes=rec.size_bytes,
        extracted_chars=rec.extracted_chars,
    )
    return {"ok": True, "file": _public_workspace_file(rec)}


router.add_api_route(
    "/threads/{thread_id}/files", upload_thread_file, methods=["POST"], route_class_override=_UploadRoute,
    summary="上传附件到当前会话工作区（支持图片、文本与 PDF/Word/Excel）",
)


@router.get("/threads/{thread_id}/files/download", summary="下载当前会话工作区文件（原样安全下载）")
async def download_thread_file(thread_id: str, req: Request, path: str = Query(..., min_length=1),
                               sha256: str | None = Query(None, pattern="^[a-f0-9]{64}$")):
    scope = await caller_scope_async(req)
    store = req.app.state.runtime.store
    try:
        await asyncio.to_thread(store.own_thread, scope, thread_id)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc

    try:
        norm_path = normalize_logical_path(path)
    except ValueError as exc:
        raise HTTPException(400, f"非法文件路径：{exc}") from exc
    if norm_path == ".":
        raise HTTPException(400, "不能下载目录根路径")

    await require_access_async(req, scope, "artifact:read", workspace_resource(thread_id, norm_path))
    raw_bytes, rec, err = await asyncio.to_thread(store.read_workspace_bytes, thread_id, norm_path, sha256=sha256)
    if err or raw_bytes is None or rec is None:
        raise HTTPException(404, "该历史文件版本已不可用" if sha256 else "文件不存在")

    media_type = safe_download_content_type(rec.logical_path, rec.content_type)
    return Response(
        content=raw_bytes,
        media_type=media_type,
        headers={
            "Content-Disposition": build_content_disposition(rec.logical_path),
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
            "Cache-Control": "private, no-store",
        },
    )


@router.delete("/threads/{thread_id}/files", summary="删除工作区文件")
async def delete_thread_file(
    thread_id: str, req: Request, path: str = Query(..., min_length=1),
    draft_sha256: str | None = Query(None, pattern="^[a-f0-9]{64}$"),
):
    scope = await caller_scope_async(req)
    store = req.app.state.runtime.store
    try:
        await asyncio.to_thread(store.own_thread, scope, thread_id)
        norm_path = normalize_logical_path(path)
        await require_access_async(req, scope, "artifact:write", workspace_resource(thread_id, norm_path))
        await asyncio.to_thread(store.delete_workspace_file, thread_id, norm_path, draft_sha256=draft_sha256)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    return {"ok": True}
