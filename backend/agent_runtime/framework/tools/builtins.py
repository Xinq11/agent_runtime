"""Workspace file and paginated tool-output built-ins."""

from __future__ import annotations

import asyncio
import json
import posixpath
import re
from typing import Any, Optional

from agent_runtime.framework.core.contracts import ExecutionContext, RiskLevel, StorageQuotaExceeded, ToolResult
from agent_runtime.framework.core.contracts.artifacts import WorkspaceVersionConflict
from agent_runtime.framework.core.security import (
    AccessControlError,
    AuthorizationError,
    ResourceRef,
    enforce_check,
)
from agent_runtime.framework.core.security.models import readable_workspace_paths, workspace_resource
from agent_runtime.framework.core.storage import ArtifactStorageProtocol
from agent_runtime.framework.tools.registry import ToolRegistry, ToolSpec

MAX_WORKSPACE_FILE_BYTES = 1024 * 1024  # 1 MiB
_SAFE_PATH_RE = re.compile(r"^[A-Za-z0-9_\u4e00-\u9fff./()（） -]+$")


def normalize_logical_path(raw: str) -> str:
    """Validate and normalize a logical workspace path, rejecting traversal or absolute paths."""
    if not isinstance(raw, str):
        raise ValueError("path must be a string")
    cleaned = raw.strip().replace("\\", "/")
    if cleaned in ("", "."):
        return "."
    if cleaned.startswith("/") or "\x00" in cleaned or not _SAFE_PATH_RE.match(cleaned):
        raise ValueError("invalid logical path")
    norm = posixpath.normpath(cleaned)
    if norm == ".." or norm.startswith("../") or norm.startswith("/"):
        raise ValueError("path traversal forbidden")
    return norm


def _read_error(code, message):
    return ToolResult("", "read", message, ok=False, error_code=code)


def _search_file_content(
    path: str,
    version: int,
    content: str,
    query: str,
    *,
    is_pdf: bool = False,
    max_hits: int = 20,
    context_chars: int = 120,
) -> str:
    """Scan full text for query terms and return hit offsets (and PDF page numbers) with snippets."""
    terms = [t for t in query.strip().split() if t]
    if not terms:
        return f"[file={path} v{version} query='' matches=0 total_chars={len(content)}]"
    pattern = re.compile("|".join(re.escape(t) for t in terms), re.IGNORECASE)
    page_markers = [(m.start(), int(m.group(1))) for m in re.finditer(r"(?m)^\[Page (\d+)/\d+\]\n", content)] if is_pdf else []

    def _page_for(pos: int) -> Optional[int]:
        current = None
        for start, pno in page_markers:
            if start <= pos:
                current = pno
            else:
                break
        return current

    total_matches = 0
    hits: list[str] = []
    last_snippet_end = -1
    for match in pattern.finditer(content):
        total_matches += 1
        pos = match.start()
        if len(hits) >= max_hits or pos < last_snippet_end:
            continue
        start = max(0, pos - context_chars)
        end = min(len(content), match.end() + context_chars)
        last_snippet_end = end
        snippet = content[start:end].replace("\n", " ").strip()
        pno = _page_for(pos)
        loc = f"offset={start}" + (f" page={pno}" if pno is not None else "")
        hits.append(f"#{len(hits) + 1} [{loc}] ...{snippet}...")

    header = f'[file={path} v{version} query="{query.strip()}" matches={total_matches} shown={len(hits)} total_chars={len(content)}]'
    if not hits:
        return f"{header}\n未在全文中匹配到关键词，可尝试更换同义词或使用 offset/limit 分页读取。"
    footer = "提示：可按上述 offset（或 PDF 的 page）调用 read 精准读取完整段落。"
    return "\n".join([header, *hits, footer])


def register_immutable_builtin_tools(
    registry: ToolRegistry,
    store: ArtifactStorageProtocol,
    *,
    access_controller: Optional[Any] = None,
) -> None:
    """Register workspace, output paging and clarification tools."""

    async def handle_read(args: dict, ctx: ExecutionContext) -> Any:
        raw_path = args.get("path", ".")
        try:
            path = normalize_logical_path(str(raw_path))
        except ValueError as exc:
            return ToolResult("", "read", f"[invalid_path] {exc}", ok=False, error_code="invalid_path")

        if access_controller is not None:
            await enforce_check(access_controller, ctx.auth_scope, "artifact:read",
                                workspace_resource(ctx.thread_id, path))
        if path == ".":
            files = await asyncio.to_thread(store.list_workspace_files, ctx.thread_id)
            if access_controller is not None:
                visible = await readable_workspace_paths(
                    access_controller, ctx.auth_scope, ctx.thread_id, (f.logical_path for f in files)
                )
                files = [f for f in files if f.logical_path in visible]
            if not files:
                return "当前会话工作区暂无文件。"
            return json.dumps(
                [
                    {
                        "path": f.logical_path,
                        "version": f.version,
                        "size_bytes": f.size_bytes,
                        "content_type": f.content_type,
                        "extracted_chars": f.extracted_chars,
                    }
                    for f in files
                ],
                ensure_ascii=False,
            )

        raw_offset = args.get("offset")
        raw_limit = args.get("limit")
        offset = 0 if raw_offset is None else int(raw_offset)
        limit = 4000 if raw_limit is None else min(int(raw_limit), 8000)
        if offset < 0 or limit < 1:
            return ToolResult("", "read", "[invalid_args] offset/limit invalid", ok=False, error_code="invalid_args")

        version = args.get("version", "attached")
        if version == "attached":
            digest = ctx.attachment_hashes.get(path)
        elif version == "latest":
            digest = None
        elif isinstance(version, str) and re.fullmatch("[0-9a-f]{64}", version):
            digest = version
        else:
            return _read_error("invalid_args", "version 必须是 attached、latest 或附件的 SHA-256")
        content, meta, err = await asyncio.to_thread(store.read_workspace_file, ctx.thread_id, path, sha256=digest)
        if err or content is None or meta is None:
            code = err or "file_not_found"
            if code == "file_not_found":
                available = await asyncio.to_thread(store.list_workspace_files, ctx.thread_id)
                if access_controller is not None and available:
                    visible = await readable_workspace_paths(
                        access_controller, ctx.auth_scope, ctx.thread_id, (f.logical_path for f in available)
                    )
                    available = [f for f in available if f.logical_path in visible]
                if available:
                    listing = ", ".join(f.logical_path for f in available[:10])
                    return ToolResult(
                        "",
                        "read",
                        f"[file_not_found] {path}。当前工作区可用文件：{listing}（请核对路径后重试）",
                        ok=False,
                        error_code="file_not_found",
                    )
                return ToolResult("", "read", f"[file_not_found] {path}。当前工作区暂无文件。", ok=False, error_code="file_not_found")
            if code == "file_expired":
                return ToolResult("", "read", f"[file_expired] {path} 已超过保留期限并失效。", ok=False, error_code="file_expired")
            return ToolResult("", "read", f"[{code}] {path}", ok=False, error_code=code)

        def read_result(text, **metadata):
            metadata["read_file"] = {"path": path, "sha256": meta.sha256}
            return ToolResult("", "read", text, metadata=metadata)

        page = args.get("page", 1)
        mode = args.get("mode", "text")
        if type(page) is not int or page < 1 or mode not in ("text", "vision"):
            return _read_error("invalid_page", "页码从 1 开始，模式为 text 或 vision")
        if meta.content_type.startswith("image/") or (mode == "vision" and meta.content_type == "application/pdf"):
            if args.get("query"):
                return _read_error("invalid_args", "图片或视觉模式不支持 query 文本检索，请直接读取原图")
            ref: dict[str, str | int] = {"path": path, "sha256": meta.sha256}
            if meta.content_type == "application/pdf":
                total_pages = await asyncio.to_thread(store.workspace_pdf_page_count, meta)
                if page > total_pages:
                    return _read_error("invalid_page", f"PDF 共 {total_pages} 页，请选择范围内的页码")
                ref["page"] = page
            return read_result(f"[视觉读取 {path}]", visuals=[ref])
        raw_query = args.get("query")
        if raw_query is not None:
            if not isinstance(raw_query, str) or not raw_query.strip():
                return _read_error("invalid_args", "query 必须是非空字符串")
            return read_result(_search_file_content(
                path,
                meta.version,
                content,
                raw_query,
                is_pdf=(meta.content_type == "application/pdf"),
            ))
        visual_pages = []
        end = min(offset + limit, len(content))
        is_pdf = meta.content_type == "application/pdf"
        if "page" in args and is_pdf:
            pages = re.split(r"(?m)^\[Page (\d+)/\d+\]\n", content)
            selected = dict(zip(pages[1::2], pages[2::2])).get(str(page))
            if selected is None:
                return _read_error("invalid_page", "页码超出可提取范围")
            content = selected
            end = min(offset + limit, len(content))
            visual_pages = [page]
        elif is_pdf:
            # Preserve global character offsets and include the visible original page(s).
            # Bound each chunk to two page images, including for image-only documents.
            markers = list(re.finditer(r"(?m)^\[Page (\d+)/(\d+)\]\n", content))
            for i, marker in enumerate(markers):
                next_start = markers[i + 1].start() if i + 1 < len(markers) else len(content)
                if next_start <= offset:
                    continue
                if marker.start() >= end:
                    break
                if len(visual_pages) == 2:
                    end = marker.start()
                    break
                visual_pages.append(int(marker[1]))
            if not markers and content:
                visual_pages = [1]
        total = len(content)
        if offset >= total:
            return read_result(f"[file={path} v{meta.version} chars={total}..{total}/{total} has_more=false EOF]")
        sliced = content[offset:end]
        if end < total:
            header = f"[file={path} v{meta.version} chars={offset}..{end}/{total} has_more=true next_offset={end}]"
        else:
            header = f"[file={path} v{meta.version} chars={offset}..{end}/{total} has_more=false]"
        if visual_pages:
            refs = [{"path": path, "page": n, "sha256": meta.sha256} for n in visual_pages]
            return read_result(f"{header}\n原页 {visual_pages} 随附，按原页核对排版与段落归属。\n{sliced}",
                               visuals=refs)
        return read_result(f"{header}\n{sliced}")

    def version_conflict(path: str) -> ToolResult:
        return ToolResult("", "write", f"[version_conflict] {path} 已变化，请用 read(version='latest') 核对后再编辑。",
                          ok=False, error_code="version_conflict")

    async def handle_write(args: dict, ctx: ExecutionContext) -> ToolResult:
        try:
            path = normalize_logical_path(str(args["path"]))
        except ValueError as exc:
            return ToolResult("", "write", f"[invalid_path] {exc}", ok=False, error_code="invalid_path")
        if path == ".":
            return ToolResult("", "write", "[invalid_path] path cannot be directory root", ok=False, error_code="invalid_path")

        if access_controller is not None:
            try:
                await enforce_check(access_controller, ctx.auth_scope, "artifact:write",
                                    workspace_resource(ctx.thread_id, path))
            except AuthorizationError as exc:
                return ToolResult("", "write", f"[permission_denied] {exc.reason}", ok=False, error_code="permission_denied")
            except AccessControlError as exc:
                return ToolResult("", "write", f"[acl_error] {exc}", ok=False, error_code="acl_error")
        expected = ctx.edit_hashes.get(path, ctx.attachment_hashes.get(path))
        old_text = args.get("old_text")
        new_text = args.get("new_text")
        if old_text is not None or new_text is not None:
            if "content" in args:
                return ToolResult(
                    "", "write", "[invalid_args] 整文件写入(content)与局部替换(old_text/new_text)不可同时传入",
                    ok=False, error_code="invalid_args",
                )
            if not isinstance(old_text, str) or not old_text or not isinstance(new_text, str):
                return ToolResult(
                    "", "write", "[invalid_args] 局部替换要求非空字符串 old_text 与字符串 new_text",
                    ok=False, error_code="invalid_args",
                )
            if access_controller is not None:
                try:
                    await enforce_check(access_controller, ctx.auth_scope, "artifact:read",
                                        workspace_resource(ctx.thread_id, path))
                except AuthorizationError as exc:
                    return ToolResult("", "write", f"[permission_denied] {exc.reason}", ok=False, error_code="permission_denied")
                except AccessControlError as exc:
                    return ToolResult("", "write", f"[acl_error] {exc}", ok=False, error_code="acl_error")
            existing, meta, err = await asyncio.to_thread(store.read_workspace_file, ctx.thread_id, path)
            if expected is not None and (meta is None or meta.sha256 != expected):
                return version_conflict(path)
            if err or existing is None or meta is None:
                return ToolResult(
                    "", "write", f"[{err or 'file_not_found'}] {path}，局部替换要求文件已存在，或改用 content 整文件写入",
                    ok=False, error_code=err or "file_not_found",
                )
            ctype = (getattr(meta, "content_type", "") or "").lower()
            if ctype and not (ctype.startswith("text/") or "json" in ctype or "xml" in ctype):
                return ToolResult(
                    "", "write", f"[invalid_args] {path} 为二进制附件（{ctype}），不支持局部替换，请另存为新文本文件。",
                    ok=False, error_code="invalid_args",
                )
            expected = meta.sha256
            matches = existing.count(old_text)
            if matches == 0:
                return ToolResult(
                    "", "write", f"[edit_not_found] 未在 {path} 中找到待替换片段，请先用 read 核对原文。",
                    ok=False, error_code="edit_not_found",
                )
            if matches > 1:
                return ToolResult(
                    "", "write", f"[edit_ambiguous] {path} 中匹配到 {matches} 处相同片段，请补充更多前后文使 old_text 唯一。",
                    ok=False, error_code="edit_ambiguous",
                )
            content = existing.replace(old_text, new_text, 1)
        else:
            if not isinstance(args.get("content"), str):
                return ToolResult("", "write", "[invalid_args] content must be string", ok=False, error_code="invalid_args")
            content = args["content"]
        if len(content.encode("utf-8")) > MAX_WORKSPACE_FILE_BYTES:
            return ToolResult("", "write", "[file_too_large] max 1 MiB", ok=False, error_code="file_too_large")

        content_type = str(args.get("content_type") or "text/plain; charset=utf-8")
        try:
            rec = await asyncio.to_thread(
                store.write_workspace_file,
                ctx.thread_id,
                path,
                content,
                actor_id=ctx.auth_scope.user_id,
                run_id=ctx.run_id or None,
                content_type=content_type,
                expected_sha256=expected,
            )
        except WorkspaceVersionConflict:
            return version_conflict(path)
        except StorageQuotaExceeded as exc:
            return ToolResult("", "write", f"[{exc.code}] {exc}", ok=False, error_code=exc.code)
        receipt = {
            "path": rec.logical_path,
            "version": rec.version,
            "size_bytes": rec.size_bytes,
            "oss_key": rec.oss_key,
            "sha256": rec.sha256,
        }
        return ToolResult("", "write", json.dumps(receipt, ensure_ascii=False),
                          metadata={"written_file": {"path": rec.logical_path, "sha256": rec.sha256}})

    async def handle_read_output(args: dict, ctx: ExecutionContext) -> Any:
        if not isinstance(args["ref_id"], str):
            return ToolResult("", "read_tool_output", "[invalid_args] ref_id", ok=False, error_code="invalid_args")
        if access_controller is not None:
            await enforce_check(
                access_controller, ctx.auth_scope, "artifact:read",
                ResourceRef(kind="artifact", id=args["ref_id"], owner_id=ctx.auth_scope.user_id),
            )
        page, error = await asyncio.to_thread(
            store.read_tool_output_page,
            ctx,
            args["ref_id"],
            args.get("offset", 0),
            args.get("limit", 4000),
        )
        if error:
            return ToolResult("", "read_tool_output", f"[{error}]", ok=False, error_code=error)
        return page

    async def handle_ask_user(args: dict, ctx: ExecutionContext) -> Any:
        question = args.get("question")
        if not isinstance(question, str) or not question.strip():
            return ToolResult("", "ask_user", "[invalid_args] question 必须是非空字符串", ok=False, error_code="invalid_args")
        options = args.get("options") or []
        return json.dumps(
            {
                "question": question.strip(),
                "answer": ctx.approval_reason.strip() if ctx.approval_reason else "已确认",
                "options": options,
            },
            ensure_ascii=False,
        )

    registry.register_builtin(
        ToolSpec(
            name="read",
            description="读取工作区文件（path='.' 列表；长文先传 query 全文定位，再按 offset/limit 分页；PDF/扫描页可用 page 与 mode=vision）。",
            risk_level=RiskLevel.READ,
            handler=handle_read,
            bypass_truncation=True,
            parameters_schema={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "default": "."},
                    "query": {"type": "string", "description": "关键词全文检索，返回命中 offset/页码与片段"},
                    "version": {"type": "string", "description": "attached | latest | SHA-256"},
                    "page": {"type": "integer", "minimum": 1},
                    "mode": {"type": "string", "enum": ["text", "vision"]},
                    "offset": {"type": "integer", "default": 0},
                    "limit": {"type": "integer", "default": 4000},
                },
                "required": [],
                "additionalProperties": False,
            },
        )
    )

    registry.register_builtin(
        ToolSpec(
            name="write",
            description="写入或更新工作区文件；新建/重写传 content，局部修改传 old_text 与 new_text 精确替换。",
            risk_level=RiskLevel.WRITE,
            handler=handle_write,
            parameters_schema={
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                    "old_text": {"type": "string"},
                    "new_text": {"type": "string"},
                    "content_type": {"type": "string", "default": "text/plain; charset=utf-8"},
                },
                "required": ["path"],
                "additionalProperties": False,
            },
        )
    )

    registry.register_builtin(
        ToolSpec(
            name="read_tool_output",
            description="按 offset/limit 分页读取超限落盘的工具输出（ref_id）。",
            risk_level=RiskLevel.READ,
            handler=handle_read_output,
            bypass_truncation=True,
            parameters_schema={
                "type": "object",
                "properties": {
                    "ref_id": {"type": "string"},
                    "offset": {"type": "integer", "default": 0},
                    "limit": {"type": "integer", "default": 4000},
                },
                "required": ["ref_id"],
                "additionalProperties": False,
            },
        )
    )

    registry.register_builtin(
        ToolSpec(
            name="ask_user",
            description="意图不明或缺少关键参数时暂停并向用户发起结构化澄清提问；options 仅列具体方案，勿含“其他/自定义”项（界面自带输入框）。",
            risk_level=RiskLevel.HIGH_RISK,
            handler=handle_ask_user,
            parameters_schema={
                "type": "object",
                "properties": {
                    "question": {"type": "string"},
                    "options": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["question"],
                "additionalProperties": False,
            },
        )
    )
